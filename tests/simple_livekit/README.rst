simple-livekit
==============

Record one camera and microphone in a local LiveKit room. Kill the Django
worker just after LiveKit accepts Start, then recover the original MP4.
The browser, webhook receiver and Egress service keep running.

Run locally
-----------

Use Docker Compose with at least four CPU cores available. From the
django-fsm checkout, run the following commands.

.. code-block:: console

    cd tests/simple_livekit
    docker compose up --build

Open http://localhost:8000 in one browser tab. The page uses
`Viewflow Material <https://github.com/viewflow/material>`_ components.
The image includes the browser SDK, components and fonts. Only the initial
build and image pulls need internet access. The credentials are public demo
values. Keep the ports on localhost.

Manual smoke test
-----------------

1. Choose **Enable camera & mic** and grant access. Start recording, wait a
   few seconds, then stop. Check that **Ready** shows a playable MP4 with
   audio. **Recordings** opens recent files.
2. Choose **New recording**, enable the camera and turn on **Simulate a
   crash**. Start again. Leave the tab open. Look for **Worker stopped**,
   state **New**, version 1, pending **start** and an empty Egress ID.
   The event log can already show the ID from LiveKit.
3. Choose **Restart worker**. After the verified callback, expect
   **Recording**, version 2 and the same ID. The log should show exactly
   one Start. Stop and play the video. It should include the time the
   worker was down. Check for one file per recording with
   ``docker compose exec egress ls -lh /out``.
4. Start another recording. In a second terminal in this directory, replace
   ``EG_ID`` with the displayed ID and call LiveKit directly.

   .. code-block:: console

       docker compose exec web python -c 'import asyncio; from tests.simple_livekit.services import stop; asyncio.run(stop("EG_ID"))'

   Expect **Ready** with zero Stop calls from Django. Start another recording
   to check that the room is free.

Use ``docker compose down`` to stop the demo. The SQLite database and videos
stay in named volumes. Adding ``-v`` deletes both, including all recordings.

How recovery works
------------------

The room has one active recording at a time. Reading ``self.start.key``
claims the row before the call. LiveKit receives a
`per-request webhook <https://docs.livekit.io/reference/other/egress/api/>`_
and a file path containing the recording ID and key. The receiver
`verifies the signature and body <https://docs.livekit.io/intro/basics/rooms-participants-tracks/webhooks-events/>`_
and checks the room, publisher and output path against the request.
It stores events by event ID even while the worker is down.

The worker copies the verified egress ID into the declared result and
calls ``start.reconcile(key)``. django-fsm checks the local claim and saves
the result. LiveKit does not need to deduplicate Start. If no proof arrives,
the operation stays pending, even after a restart. Investigate the remote
outcome before taking further action.

A matching end event also handles stops outside Django. Playback requires
a successful end and a nonempty local file. An Egress failure releases the
room and shows **Failed**. Old events stay with their original recording.

Tests without a LiveKit server
------------------------------

Run from the repository root in a virtual environment. The fake service
logs every Start to a file that survives the worker process. The tests use
real SQLite writes, signed SDK events and a child process that exits
before the database can save the ID.

.. code-block:: console

    python -m pip install -e '.[django]' livekit-api==1.2.3
    python -m django test tests.simple_livekit --settings=tests.simple_livekit.settings

Why these cases matter
----------------------

Three reports from La Suite Meet illustrate the symptoms behind the tests.

* `Meet #525 <https://github.com/suitenumerique/meet/issues/525>`_ describes
  a stopped recorder that still occupies the room. The failure test checks
  that a new recording can start.
* `Meet #1448 <https://github.com/suitenumerique/meet/issues/1448>`_ reports
  a room returning HTTP 409 after an external stop. Step 4 exercises that
  path. The test also delivers old events during the next recording.
* `Meet #1527 <https://github.com/suitenumerique/meet/issues/1527>`_ discusses
  a stored file that users cannot play. The crash test checks the actual
  bytes served to the browser after the file appears.

The injected crash in step 2 is a separate experiment. It illustrates the
gap between `starting a worker and saving its ID
<https://github.com/suitenumerique/meet/blob/main/src/backend/core/recording/worker/mediator.py#L49-L69>`_.
This demo runs independently of Meet.
