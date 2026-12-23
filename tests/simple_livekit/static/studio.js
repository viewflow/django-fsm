const $ = id => document.getElementById(id);
const room = new LivekitClient.Room();
let session = {}, fresh = false, busy = false, error = '', lastLog;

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
    headers: {'X-CSRFToken': document.cookie.match(/csrftoken=([^;]+)/)[1]},
  });
  if (!response.ok) throw Error(response.status === 409 ? 'A recording is already active.' : 'Request failed. Check the server log.');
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
    $('crash').checked = fresh = false;
  }
});
onClick('restart', () => command('restart'));
onClick('again', () => { fresh = true; });
$('library').onclick = () => {
  $('clips').textContent = session.videos?.length ? '' : 'No recordings yet.';
  for (const id of session.videos || []) {
    const link = document.createElement('a');
    link.href = '/video/' + id + '/';
    link.textContent = 'Play recording #' + id;
    link.target = '_blank';
    $('clips').append(link);
  }
  document.querySelector('dialog').showModal();
};
$('close').onclick = () => document.querySelector('dialog').close();

const messages = {
  Start: 'Start sent to LiveKit', Stop: 'Stop sent to LiveKit',
  Started: 'LiveKit accepted Start', Recovered: 'Recovered original egress ID',
  Finished: 'LiveKit finished recording', Failed: 'Recording failed', Error: 'Worker error',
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
  const ready = !fresh && s.state === 'ready' && s.videos.includes(s.id);
  const connected = room.state === 'connected';
  const state = fresh && !active ? 'new' : s.state;
  $('worker').textContent = s.worker ? 'Worker online' : 'Worker stopped';
  $('worker').className = 'badge ' + (s.worker ? 'ok' : 'warn');
  $('state').textContent = state[0].toUpperCase() + state.slice(1);
  $('state').className = 'badge ' + (state === 'failed' ? 'warn' : state === 'ready' ? 'ok' : '');
  $('version').textContent = fresh && !active ? 0 : s.version || 0;
  $('pending').textContent = s.pending || '—';
  $('egress').textContent = fresh && !active ? '—' : s.egress || '—';
  $('restart').hidden = s.worker;
  const notice = error || (!s.worker ? 'Worker stopped. Restart it to recover from verified events.' :
    s.pending ? 'Waiting for LiveKit to confirm ' + s.pending + '. The worker will not send it again.' :
    state === 'processing' ? 'Waiting for LiveKit to finish writing the video.' :
    state === 'ready' && !ready ? 'The output file is missing.' : '');
  $('notice').hidden = !notice;
  $('notice').firstElementChild.textContent = notice;
  $('playback').hidden = !ready;
  if (ready) {
    const url = '/video/' + s.id + '/';
    if ($('playback').getAttribute('src') !== url) {
      $('playback').src = url;
      $('download').href = url + '?download';
      room.disconnect();
    }
  } else $('playback').pause();
  $('mode').hidden = ready;
  $('mode').textContent = s.pending === 'start' ? 'Start pending' : live ? 'Recording' : 'Preview';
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
  $('record').disabled = !s.worker || !!s.pending || (live ? s.stopping : !!active || !connected || !local.isCameraEnabled);
  $('timer').textContent = new Date(active ? Math.max(0, Date.now() - Date.parse(s.created)) : 0).toISOString().slice(11,19);
  events(fresh && !active ? [] : s.events);
}

async function refresh() {
  try {
    const next = await (await fetch('/status/', {cache:'no-store'})).json();
    if (busy) return;
    if (next.id !== session.id) fresh = false;
    session = next;
    render(session);
  } catch (e) {
    $('worker').textContent = 'Reconnecting…';
    $('record').disabled = true;
    console.error(e);
  }
}
await customElements.whenDefined('material-button');
await refresh();
setInterval(() => { if (!busy) refresh(); }, 1000);
