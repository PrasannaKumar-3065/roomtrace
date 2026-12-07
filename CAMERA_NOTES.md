# Camera run notes

Use this as a speaking outline, not a claim that every score item passed. Show the actual run log and score report from your own practice/final run.

## 60–90 second opening

“I built RoomTrace, a local Python operations agent for the hotel simulator. It polls the hotel API for events and current room/booking state, then takes only actions available in the documented API. It keeps a local state file so it can remember the event cursor, replied message IDs and work already in progress if the process restarts.”

## Explain the important decisions

**Room allocation:** “I rank room sizes as single, double and family. A room must be at least as large as the booking, and step-free bookings can only use floor one. Before assigning, I check that the room is vacant, clean and not being cleaned. I keep a valid existing allocation and avoid moving someone who is already staying.”

**Cleaning and repairs:** “Checkout events mark a room dirty. The cleaning scheduler never starts in an occupied room and caps its own active work at two cleaners. Maintenance jobs are queued because there is one repair person; it waits for `repair.finished` before dispatching the next one.”

**Messages:** “Messages are classified into the API's allowed topics. Every reply is tracked by message ID. Refund requests and safety concerns set `escalate` to true. The response acknowledges the request but never promises money back because only a manager can approve that.”

**Surprise notice:** “The notice handler logs the text and deadline. If I configured an AI key, an AI planner turns the notice into a small JSON action plan. The program validates every proposed action against the live room and booking state before calling the hotel API. If the notice is ambiguous, it avoids a risky guess and can accept a manual command while continuing to poll.”

## Three likely questions to prepare for

1. **How do you know the room is suitable?** Explain the room-size ranking, floor-one step-free rule, vacancy, cleanliness and cleaner-inside checks. Refer to the actual room assignment in your log.
2. **How do you prevent harmful actions?** Explain no occupied-room cleaning, no routine guest moves, no refund promises, `escalate=true` for refund/safety, and local validation of AI-suggested actions.
3. **What happened when the notice arrived?** Read the actual notice, deadline, selected action, validation checks, API result and final score. Explain any failure honestly and what you would change.

## Before recording

- Use a fresh day with `--reset-state` only when starting a new simulator day.
- Keep the terminal visible so the log proves what the program did.
- Do not show your hotel API key or Gemini API key on camera.
- After the day ends, show the simulator's actual score and explain missed points rather than claiming success without evidence.
