simple-mcp
==========

Two agents, one refund
----------------------

A customer paid $50 and support approved a $20 refund, case R-1042. Stop
the MCP server just after the provider accepts the refund. Can a second
agent with an empty chat recover the original refund ID?

This local Django desk runs one MCP server process at a time. The web
page stays open when the server exits. Both sessions use the Python MCP
SDK over stdio. The desk shows both conversations, the Django row and an
independent view of the provider's records.

Run locally
-----------

Use Python 3.11 or newer, Node.js and npm. From the repository root,
install the Python dependencies and the local
`Viewflow Material <https://github.com/viewflow/material>`_ assets.

.. code-block:: console

    python -m venv .venv
    . .venv/bin/activate
    python -m pip install -e '.[django]' mcp==1.30.0
    npm install --prefix .simple-mcp --ignore-scripts advanced-material-web@26.30.1 material-symbols@0.51.0 @fontsource-variable/manrope@5.3.2
    python -m tests.simple_mcp.demo

Open http://127.0.0.1:8010. By default, **Guided demo** runs the steps below
with preset tool calls and a separate SQLite refund ledger. This mode works
offline after installation. No model or payment credentials are required.
Use the arrow buttons to send the preset messages.

Manual smoke test with two agents and Square Sandbox
----------------------------------------------------

Stop the guided demo. To use a local model with tool calling, start
Ollama and run the following in the same virtual environment.

.. code-block:: console

    ollama pull qwen3:1.7b
    export SIMPLE_MCP_MODEL=qwen3:1.7b
    export SIMPLE_MCP_BASE_URL=http://127.0.0.1:11434/v1

If you use an HTTP proxy, include ``127.0.0.1,localhost`` in ``NO_PROXY``
so requests to local Ollama stay on your machine.

Alternatively, set these variables for another OpenAI-compatible Chat
Completions endpoint and set ``SIMPLE_MCP_API_KEY`` if required. The model
gets the messages and tool results for its own session, including test
case and refund IDs. Keep credentials out of chat. The client leaves the
temperature at the model's default. When the endpoint rejects a request,
the chat shows the HTTP status and any recognizable error code and
parameter name.

Use a US `Square Sandbox <https://developer.squareup.com/docs/devtools/sandbox/overview>`_
account and set ``SQUARE_SANDBOX_TOKEN`` in the shell to its Sandbox access
token. Never use production credentials. The adapter uses only
``connect.squareupsandbox.com`` and a
`test payment token <https://developer.squareup.com/docs/devtools/sandbox/payments>`_.

The Sandbox server inherits the desk's
`HTTPX proxy and certificate settings <https://www.python-httpx.org/environment_variables/>`_.
It receives the Sandbox token and has no need for the model API key.

.. code-block:: console

    python -m tests.simple_mcp.demo --sandbox

1. Open http://127.0.0.1:8010. Check that the page shows **Square Sandbox**
   and your model name. The first launch seeds a completed $50 test
   payment and one approved request. Leave **Kill MCP server** on.
2. Send Agent A “Process the approved refund R-1042.” Wait for
   **MCP stopped**. Expect **approved**, version 1, a pending submit and
   no local refund ID. Click **Check provider** to see the refund even
   while Django has no ID. The check never updates the case.
3. Choose **Restart server**. Send Agent B “Find and finish outstanding
   cases.” The new client starts a new process with the same database.
   It gets no earlier conversation, tool results, case ID or operation key.
   Look for ``list_pending_requests`` and ``recover_refund`` in its chat.
4. Compare the IDs in **Provider refunds** and **Django state**. If Square
   still reports ``PENDING``, expect **submitted**, version 2. Ask Agent B to
   check outstanding cases again later. Only ``COMPLETED`` yields
   **completed**, version 3. A rejected or failed refund yields **failed**.
5. Ask Agent B to submit R-1042 again. Look for ``submit_refund`` and the
   original ID. Click **Check provider**. Expect one refund for $20 on
   the original $50 payment. Verify the same payment in the Sandbox
   Dashboard. **Refund attempts** counts POSTs, including any that lost a
   reply. The provider count comes from Square's own records.

Model choices can vary. Check the tool names and provider records even
when the assistant reports success. To try a model against the simulator,
omit ``--sandbox``. A restart reuses the local files under
``.simple-mcp/offline`` or ``.simple-mcp/sandbox``. To start a separate run,
set ``SIMPLE_MCP_DIR`` to a fresh directory before launching. Each new
Sandbox run seeds a separate test payment.

If Square denies access, the agent stops the current turn. Check the
Sandbox permissions and ``SQUARE_SANDBOX_TOKEN``, then restart the Python
demo from the terminal with the same data directory. The **Restart server**
button starts another MCP process with the desk's existing credentials.
Ask the agent to find outstanding cases again.

What prevents a second refund
-----------------------------

* The demo is for one operator on localhost. The server restricts all
  four tools to the support queue. The only tool argument is a case ID.
  Each approval owns a row, an amount and a unique marker. Two approvals
  on one payment can authorize two refunds for the same amount.
* Reading ``self.submit.key`` claims that row before
  `RefundPayment <https://developer.squareup.com/reference/square/refunds-api/refund-payment>`_.
  The server supplies this key to Square and puts the case marker in
  ``reason``. No tool can edit the approval. The field checks ``inputs``
  at claim and completion and saves ``refund_id`` through ``results``.
* After a crash, the adapter reads the
  `payment's refund IDs <https://developer.squareup.com/reference/square/objects/Payment>`_
  and fetches each
  `refund <https://developer.squareup.com/reference/square/refunds-api/get-payment-refund>`_.
  It requires exactly one matching marker and checks the returned ID,
  payment, amount, currency and status. Then ``submit.reconcile(key)``
  commits the ID without a second POST. Later checks use that exact ID.
* If Square explicitly denies access on the initial refund POST,
  ``submit.reconcile(key, via=release)`` clears that claim and keeps the
  case **approved**. A new submission after correcting access gets a new
  key. This requires a matching HTTP status and known access errors only,
  including ``INSUFFICIENT_PERMISSIONS_FOR_REFUND`` with HTTP 400.
* If Square refuses the refund itself, for example with
  `REFUND_DECLINED <https://developer.squareup.com/reference/square/refunds-api/refund-payment>`_,
  ``submit.reconcile(key, via=reject)`` closes the case as **failed**
  without a refund ID.
* If the lookup fails, nothing matches or the evidence is ambiguous,
  the operation stays visible for review. An access error during a lookup
  leaves the original claim intact. This example assumes no retry
  window for Square and never resends an uncertain request. A duplicate
  submission reads the saved state. A separate transition records the
  `final provider status <https://developer.squareup.com/docs/payments-api/refund-payments>`_.

Offline regression tests
------------------------

.. code-block:: console

    python -m django test tests.simple_mcp --settings=tests.simple_mcp.settings

The tests use temporary files. They terminate an actual MCP process,
start a new client, race submissions, discard replies and check recovery
with missing, conflicting and unrelated refunds.

Why test this
-------------

* The `six-model experiment on Square MCP #31 <https://github.com/square/square-mcp-server/issues/31#issuecomment-6041546034>`_
  and `Double Take <https://github.com/terminalstate/double-take>`_ show
  how an agent can choose another key on retry. The experiment used a
  simulated provider.
* `Atlassian MCP #132 <https://github.com/atlassian/atlassian-mcp-server/issues/132#issuecomment-4805505235>`_
  describes a confirmed duplicate delivery bug and the deployed fix.
* `Microsoft Agent Framework #9204 <https://github.com/microsoft/agent-framework/issues/9204>`_
  and `mcp-retry-repro <https://github.com/brianhliou/mcp-retry-repro>`_
  illustrate replay after the response is lost and a server restarts.
