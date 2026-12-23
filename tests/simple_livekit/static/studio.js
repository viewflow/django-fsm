const $ = id => document.getElementById(id);
const room = new LivekitClient.Room();
let session = {}, fresh = false, busy = false, error = '', lastLog, pendingStatus;

for (let i = 0; i < 60; i++) {
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('d', `M-5 ${195+i*2} C220 ${30+i*6} 400 ${500-i*8} 725 ${110+i*3}`);
  path.setAttribute('stroke', `hsla(${212+i*1.3},90%,76%,.45)`);
  path.setAttribute('fill', 'none');
  $('waves').append(path);
}

async function command(action, fields = {}) {
  const response = await fetch('/actions/' + action + '/', {
    method: 'POST', body: new URLSearchParams(fields),
    headers: {'X-CSRFToken': document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/)[1]},
  });
  if (!response.ok) {
    if ([409, 503].includes(response.status)) throw Error(await response.text());
    throw Error('Request failed. Check the server log.');
  }
  if (response.status === 200) return response.json();
}

function onClick(id, action) {
  $(id).onclick = async () => {
    if (busy || $(id).disabled) return;
    busy = true;
    error = '';
    try { await action(); }
    catch (e) { error = e.message; }
    finally { busy = false; await refresh(); }
  };
}

onClick('connect', async () => {
  $('connect').label = 'Connecting…';
  try {
    const {token} = await command('join');
    await room.connect('ws://' + location.hostname + ':7880', token);
    await room.localParticipant.enableCameraAndMicrophone();
    room.localParticipant.getTrackPublication(LivekitClient.Track.Source.Camera).track.attach($('preview'));
  } catch (e) {
    await room.disconnect();
    throw e;
  } finally { $('connect').label = 'Enable camera & mic'; }
});
const local = room.localParticipant;
onClick('mic', () => local.setMicrophoneEnabled(!local.isMicrophoneEnabled));
onClick('camera', () => local.setCameraEnabled(!local.isCameraEnabled));
onClick('record', async () => {
  if (session.state === 'recording') await command('stop', {id: session.id});
  else {
    await command('start', {crash: $('crash').checked});
    $('crash').checked = false;
  }
});
onClick('abandon', async () => {
  const {id, created, version} = session;
  if (confirm('Have you checked LiveKit and confirmed that this recording is no longer running? Releasing the room marks it failed. It will not stop a remote recorder.')) {
    await command('abandon', {id, created, version, confirmed: true});
  }
});
onClick('restart', () => command('restart'));
onClick('again', () => { fresh = true; });
$('library').onclick = () => {
  $('clips').textContent = session.videos?.length ? '' : 'No recordings yet.';
  for (const {id, url, partial} of session.videos || []) {
    const link = document.createElement('a');
    link.href = url;
    link.textContent = (partial ? 'Play partial recording #' : 'Play recording #') + id;
    link.target = '_blank';
    $('clips').append(link);
  }
  document.querySelector('dialog').showModal();
};
$('close').onclick = () => document.querySelector('dialog').close();

const messages = {
  Start: 'Start sent to LiveKit', Stop: 'Stop sent to LiveKit',
  Starting: 'LiveKit is starting', Ending: 'LiveKit is stopping',
  Missing: 'No matching job reported by LiveKit', Abandoned: 'Operator released the room',
  Started: 'LiveKit is recording', Recovered: 'Recovered original egress ID',
  Finished: 'LiveKit finished recording', Interrupted: 'Recording interrupted',
  Unknown: 'Unknown LiveKit status', Failed: 'Recording failed', Error: 'Worker error',
};
function events(items) {
  const key = JSON.stringify(items);
  if (key === lastLog) return;
  lastLog = key;
  const count = kind => items.filter(item => item.kind === kind).length;
  $('count').textContent = `Start × ${count('Start')}   ·   Stop × ${count('Stop')}`;
  $('log').replaceChildren();
  if (!items.length) $('log').appendChild(document.createElement('li')).textContent = 'Start a recording to see LiveKit calls and events here.';
  for (const item of [...items].reverse()) {
    const line = document.createElement('li');
    const time = document.createElement('time');
    time.textContent = new Date(item.created).toLocaleTimeString([], {hour12:false});
    line.append(time, [messages[item.kind], item.detail || item.egress_id].filter(Boolean).join(' · '));
    $('log').append(line);
  }
}

function render(s) {
  const active = s.id && ['new','recording','processing'].includes(s.state);
  const live = s.state === 'recording';
  const url = s.videos.find(clip => clip.id === s.id)?.url;
  const ready = !fresh && !!url;
  const connected = room.state === 'connected';
  const state = fresh && !active ? 'new' : s.state;
  $('worker').textContent = s.worker ? 'Worker online' : 'Worker stopped';
  $('worker').className = 'badge ' + (s.worker ? 'ok' : 'warn');
  $('state').textContent = state[0].toUpperCase() + state.slice(1);
  $('state').className = 'badge ' + (['failed', 'partial'].includes(state) ? 'warn' : state === 'ready' ? 'ok' : '');
  $('version').textContent = fresh && !active ? 0 : s.version || 0;
  $('pending').textContent = s.pending || '—';
  $('egress').textContent = fresh && !active ? '—' : s.egress || '—';
  $('restart').hidden = s.worker;
  $('abandon').hidden = !s.review || !s.worker;
  const notice = error || (!s.worker ? 'Worker stopped. Restart it to recover from verified events.' :
    s.review ? 'Check LiveKit before releasing this room. No playable recording has been confirmed.' :
    s.pending === 'start' ? 'Checking LiveKit. Start will not be sent again.' :
    s.pending === 'stop' ? 'Checking LiveKit before retrying Stop.' :
    live && !s.live ? 'Waiting for LiveKit to confirm the recorder status.' :
    state === 'processing' ? 'Waiting for LiveKit to finish writing the video.' :
    ['ready', 'partial'].includes(state) && !ready ? 'The output file is missing.' :
    state === 'partial' ? 'Recording interrupted. Only part of the session was saved.' : '');
  $('notice').hidden = !notice;
  $('notice').firstElementChild.textContent = notice;
  $('playback').hidden = !ready;
  if (ready) {
    if ($('playback').getAttribute('src') !== url) {
      $('playback').src = url;
      $('download').href = url + '&download';
      room.disconnect();
    }
  } else if ($('playback').hasAttribute('src')) {
    $('playback').removeAttribute('src');
    $('playback').load();
  }
  $('mode').hidden = ready;
  $('mode').textContent = s.pending === 'start' || (live && !s.live) ? 'Checking LiveKit' : live ? 'Recording' : 'Preview';
  $('mode').classList.toggle('live', live || s.pending === 'start');
  $('connect').hidden = ready || connected;
  $('preview').hidden = ready || !connected || !local.isCameraEnabled;
  $('mic').icon = local.isMicrophoneEnabled ? 'mic' : 'mic_off';
  $('camera').icon = local.isCameraEnabled ? 'videocam' : 'videocam_off';
  for (const id of ['mic','camera','timer','record']) $(id).hidden = ready;
  $('mic').disabled = $('camera').disabled = !connected;
  $('download').hidden = $('again').hidden = !ready;
  $('crash').disabled = !!active;
  $('record').label = s.stopping ? 'Stopping…' : live ? 'Stop recording' : 'Start recording';
  $('record').icon = live ? 'stop' : 'fiber_manual_record';
  $('record').disabled = !s.worker || !!s.pending || (live ? s.stopping || !s.live : !!active || !connected || !local.isCameraEnabled);
  $('timer').textContent = new Date(active ? Math.max(0, Date.now() - Date.parse(s.created)) : 0).toISOString().slice(11,19);
  events(fresh && !active ? [] : s.events);
}

async function refresh() {
  // A pre-Start response could reopen the previous clip and disconnect the camera.
  const request = pendingStatus = fetch('/status/', {cache:'no-store'});
  try {
    const next = await (await request).json();
    if (busy || request !== pendingStatus) return;
    if (next.created !== session.created) fresh = false;
    session = next;
    render(session);
  } catch (e) {
    if (busy || request !== pendingStatus) return;
    $('worker').textContent = 'Reconnecting…';
    $('record').disabled = true;
    console.error(e);
  } finally {
    if (request === pendingStatus) pendingStatus = null;
  }
}
await customElements.whenDefined('material-button');
await refresh();
setInterval(() => { if (!busy && !pendingStatus) refresh(); }, 1000);
