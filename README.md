# RoomTrace — autonomous hotel operations agent

RoomTrace is a local Python program for the Azzurro Hotels exercise. It polls the documented hotel API and handles room allocation, cleaning, guest messages, repairs and surprise notices. It does not need a hosted server.

## 1. Install

Python 3.10+ is recommended.

```bash
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate
pip install -r requirements.txt
```

## 2. Configure the hotel key

Copy the Bearer key displayed by the exercise page. Do not commit it to GitHub.

```powershell
# Windows PowerShell
$env:HOTEL_API_KEY="PASTE_YOUR_KEY_HERE"
```

```bash
# macOS / Linux
export HOTEL_API_KEY="PASTE_YOUR_KEY_HERE"
```

Optional AI notice understanding (recommended for an unfamiliar final-day notice):

```powershell
$env:GEMINI_API_KEY="YOUR_GEMINI_API_KEY"
$env:GEMINI_MODEL="gemini-2.5-flash"
```

The AI planner is optional. Without it, the agent uses conservative local rules and will not invent an action when the notice is ambiguous. The Gemini key is separate from the hotel key and is never sent to the hotel API. Review your provider usage/cost before enabling it. The `.env` file can list `GEMINI_API_KEY` and `GEMINI_MODEL`; do not commit your real `.env` file.

## 3. Run

First press **Start day** on the exercise page, then run:

```bash
python hotel_agent.py
```

For a new practice/final day, clear the previous day's saved event cursor and queues:

```bash
python hotel_agent.py --reset-state
```

For a final run where you want to be able to enter a manual action if the notice is ambiguous:

```bash
python hotel_agent.py --interactive-notices
```

Manual notice commands are `repair ROOM`, `clean ROOM`, `assign BOOKING_ID ROOM`, `move BOOKING_ID ROOM`, or `skip`. `move` is specifically for a guest already in-house and still checks that the destination is clean, vacant, unheld and suitable. The program keeps polling while waiting for a command.

Use `Ctrl+C` to stop safely. The event cursor and task state are saved in `hotel_agent_state.json`; `hotel_agent.log` contains a readable run log. Do not share either file publicly without checking it for guest information.

## 4. What the agent does

- Polls `/status`, `/events`, `/rooms` and `/bookings` below the five-request-per-second limit.
- Treats arrival and checkout events as operational triggers. A room is selected only when it is vacant, clean, not being cleaned, large enough and step-free compliant.
- Keeps existing suitable allocations and never moves an in-house guest just to optimise room assignments.
- Starts at most two cleanings at once; never cleans an occupied room. Checkout rooms are tracked against the four-hotel-hour cleaning target.
- Replies once to each received message. Refund requests and safety concerns set `escalate: true`; other messages set it to false. It never promises a refund.
- Queues repair requests through the single repair worker and waits for `repair.finished` before dispatching the next job.
- Reads surprise notices and extracts deadlines. Specific inspection notices requiring named rooms to be empty and clean at a stated time are handled deterministically, without depending on AI interpretation.
- For a timed inspection, RoomTrace refreshes room and booking snapshots, identifies occupants, relocates them only when a clean/suitable destination exists, prioritises cleaning the target rooms, and reserves those rooms against new arrivals through the required hold window.
- The inspection constraint is persisted in the local state file. The agent keeps checking occupancy and cleanliness, warns when the deadline is approaching or missed, and releases the room hold after the inspection window ends.
- Other unfamiliar notices can use the optional AI planner. AI proposals are validated locally before any API call. If some actions remain unresolved, `--interactive-notices` exposes manual commands even when other parts of the notice succeeded.

## 5. Important limitations

The exercise description does not specify every response body's exact shape or every possible surprise notice. The client therefore accepts common JSON wrappers (`data`, `result`, `rooms`, `bookings`, `events`) and logs API errors. The first practice run is important: review `hotel_agent.log` and the exercise score report. If the simulator returns a different event cursor or status shape, adjust the corresponding parsing function rather than changing the operational rules.

No local program can infer a room's true physical condition from an API response that does not contain that information. The agent follows the simulator's `clean`, occupancy and event data, and does not claim a suspected fault is confirmed.

## 6. Camera explanation outline

1. **Architecture:** a local polling loop, a small API client, event handlers, operational queues and a JSON state file.
2. **Room allocation:** room-type ranking is single < double < family; step-free guests are restricted to floor 1; room selection also checks vacancy, cleanliness and cleaner presence.
3. **Operations:** two cleaner slots, one repair slot, event-driven checkout and completion handling, plus message classification and exactly-once reply tracking.
4. **Escalation:** only refund or safety messages set `escalate` to true. Refund language explicitly says a manager must decide.
5. **Notice:** timed inspection constraints are parsed deterministically; guests are relocated to suitable rooms, target rooms are prioritised for cleaning and held vacant through the inspection window. Other unfamiliar notices can use constrained AI planning, with manual intervention for unresolved actions.
6. **Evidence:** show the log, final API status and score report. Be honest about any missed action and what you changed after practice.
