// Contributor License Agreement check for pull requests.
//
// Runs from the base repository (pull_request_target / issue_comment) and
// never executes pull request code. It sets the "CLA" commit status on the
// pull request head and, when a pull request is merged, stores the signature
// comments in the cla-signatures branch.

const CLA_VERSION = '1.0';
const CLA_PATH = 'CLA.rst';
const STATUS_CONTEXT = 'CLA';
const ARCHIVE_BRANCH = 'cla-signatures';
const AGREEMENT = `I agree to the django-fsm Contributor License Agreement version ${CLA_VERSION}`;
const EXEMPT_PERMISSIONS = new Set(['admin', 'maintain', 'write']);

function normalize(text) {
  return text.replace(/\s+/g, ' ').trim().toLowerCase();
}

function claLinks(body, owner, repo) {
  const pattern = new RegExp(
    `https://github\\.com/${owner}/${repo}/blob/([0-9a-f]{40})/${CLA_PATH.replace('.', '\\.')}`,
    'gi',
  );
  return [...body.matchAll(pattern)].map((match) => ({url: match[0], sha: match[1].toLowerCase()}));
}

// Returns the CLA links of a comment that states the agreement, or [].
function parseSignature(body, owner, repo) {
  if (!normalize(body).includes(normalize(AGREEMENT))) {
    return [];
  }
  return claLinks(body, owner, repo);
}

function coAuthors(message) {
  return [...message.matchAll(/^co-authored-by:\s*(.+)$/gim)].map((match) => match[1].trim());
}

function isBot(user) {
  return user.type === 'Bot' || user.login.endsWith('[bot]');
}

async function contributors(github, owner, repo, pull) {
  const commits = await github.paginate(github.rest.pulls.listCommits, {
    owner, repo, pull_number: pull.number, per_page: 100,
  });
  const users = new Map([[pull.user.login, pull.user]]);
  const unlinked = [];
  const trailers = new Set();
  for (const commit of commits) {
    if (commit.author) {
      users.set(commit.author.login, commit.author);
    } else {
      unlinked.push(`${commit.sha.slice(0, 12)} ${commit.commit.author.name} <${commit.commit.author.email}>`);
    }
    for (const trailer of coAuthors(commit.commit.message)) {
      trailers.add(trailer);
    }
  }
  return {users: [...users.values()], unlinked, coAuthors: [...trailers]};
}

async function isExempt(github, owner, repo, user) {
  if (isBot(user)) {
    return true;
  }
  try {
    const {data} = await github.rest.repos.getCollaboratorPermissionLevel({owner, repo, username: user.login});
    return EXEMPT_PERMISSIONS.has(data.permission);
  } catch (error) {
    if (error.status === 404) {
      return false;
    }
    throw error;
  }
}

// A link counts only if it points to a commit of this repository whose
// CLA.rst is the version stated in the agreement.
async function claVersionAt(github, owner, repo, sha, cache) {
  if (!cache.has(sha)) {
    cache.set(sha, (async () => {
      try {
        const {data} = await github.rest.repos.getContent({owner, repo, path: CLA_PATH, ref: sha});
        const text = Buffer.from(data.content, 'base64').toString('utf8');
        const match = text.match(/^Version (\S+)$/m);
        return match ? match[1] : null;
      } catch (error) {
        if (error.status === 404 || error.status === 422) {
          return null;
        }
        throw error;
      }
    })());
  }
  return cache.get(sha);
}

async function evaluate(github, owner, repo, pull) {
  const people = await contributors(github, owner, repo, pull);
  const comments = await github.paginate(github.rest.issues.listComments, {
    owner, repo, issue_number: pull.number, per_page: 100,
  });
  const versions = new Map();
  const signatures = [];
  const unsigned = [];
  const exempt = [];

  for (const user of people.users) {
    if (await isExempt(github, owner, repo, user)) {
      exempt.push(user.login);
      continue;
    }
    let signature = null;
    for (const comment of comments) {
      if (comment.user.id !== user.id) {
        continue;
      }
      for (const link of parseSignature(comment.body || '', owner, repo)) {
        if (await claVersionAt(github, owner, repo, link.sha, versions) === CLA_VERSION) {
          signature = {
            login: user.login,
            user_id: user.id,
            comment_id: comment.id,
            comment_url: comment.html_url,
            created_at: comment.created_at,
            updated_at: comment.updated_at,
            cla_url: link.url,
            cla_commit: link.sha,
            body: comment.body,
          };
          break;
        }
      }
      if (signature) {
        break;
      }
    }
    if (signature) {
      signatures.push(signature);
    } else {
      unsigned.push(user.login);
    }
  }
  return {signatures, unsigned, exempt, unlinked: people.unlinked, coAuthors: people.coAuthors};
}

function describe(result) {
  if (result.unsigned.length) {
    return `Missing signature: ${result.unsigned.map((login) => `@${login}`).join(', ')}`;
  }
  if (result.unlinked.length) {
    return 'Commit authors without a GitHub account need manual review';
  }
  if (result.signatures.length) {
    return `Signed by ${result.signatures.map((s) => `@${s.login}`).join(', ')}`;
  }
  return 'No external contributors';
}

async function summarize(core, pull, result) {
  const lines = [`## CLA check for #${pull.number}`, '', describe(result), ''];
  for (const s of result.signatures) {
    lines.push(`- @${s.login}: ${s.comment_url} (CLA ${s.cla_commit.slice(0, 12)})`);
  }
  for (const login of result.unsigned) {
    lines.push(`- @${login}: no valid signature comment`);
  }
  for (const login of result.exempt) {
    lines.push(`- @${login}: maintainer or bot, not required`);
  }
  for (const entry of result.unlinked) {
    lines.push(`- commit ${entry}: author is not linked to a GitHub account, check by hand`);
  }
  for (const entry of result.coAuthors) {
    lines.push(`- co-author ${entry}: check by hand`);
  }
  lines.push('', `To sign, post the comment described in ${CLA_PATH} and CONTRIBUTING.rst.`);
  await core.summary.addRaw(lines.join('\n')).write();
}

async function archive(github, owner, repo, pull, result) {
  const path = `v${CLA_VERSION}/pr-${pull.number}.json`;
  const record = {
    cla_version: CLA_VERSION,
    pull_request: pull.number,
    url: pull.html_url,
    title: pull.title,
    base: pull.base.ref,
    head_sha: pull.head.sha,
    merge_commit_sha: pull.merge_commit_sha,
    merged_at: pull.merged_at,
    merged_by: pull.merged_by && pull.merged_by.login,
    ...result,
  };
  let sha;
  try {
    const {data} = await github.rest.repos.getContent({owner, repo, path, ref: ARCHIVE_BRANCH});
    sha = data.sha;
  } catch (error) {
    if (error.status !== 404) {
      throw error;
    }
  }
  await github.rest.repos.createOrUpdateFileContents({
    owner, repo, path, sha,
    branch: ARCHIVE_BRANCH,
    message: `Record CLA signatures for #${pull.number}`,
    content: Buffer.from(`${JSON.stringify(record, null, 2)}\n`).toString('base64'),
  });
}

async function run({github, context, core}) {
  const {owner, repo} = context.repo;
  const number = context.payload.pull_request
    ? context.payload.pull_request.number
    : context.payload.issue.number;
  const {data: pull} = await github.rest.pulls.get({owner, repo, pull_number: number});
  const result = await evaluate(github, owner, repo, pull);
  await summarize(core, pull, result);

  if (pull.merged) {
    await archive(github, owner, repo, pull, result);
    return;
  }
  if (pull.state !== 'open') {
    return;
  }
  const runUrl = `${context.serverUrl}/${owner}/${repo}/actions/runs/${context.runId}`;
  await github.rest.repos.createCommitStatus({
    owner, repo,
    sha: pull.head.sha,
    context: STATUS_CONTEXT,
    state: result.unsigned.length || result.unlinked.length ? 'failure' : 'success',
    description: describe(result).slice(0, 140),
    target_url: runUrl,
  });
}

module.exports = run;
module.exports.parseSignature = parseSignature;
module.exports.coAuthors = coAuthors;
module.exports.evaluate = evaluate;
module.exports.describe = describe;
