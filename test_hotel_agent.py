import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from hotel_agent import RoomTraceAgent, classify_message, room_suitable


class FakeApi:
    base = "mock://hotel"
    def __init__(self):
        self.actions = []
        self.rooms = []
        self.bookings = []
    def get_rooms(self):
        return [dict(x) for x in self.rooms]
    def get_bookings(self):
        return [dict(x) for x in self.bookings]
    def post_action(self, endpoint, body):
        self.actions.append((endpoint, body))
        if endpoint == "assign":
            bid, destination = body["booking_id"], str(body["room"])
            booking = next((b for b in self.bookings if b["booking_id"] == bid), None)
            if booking:
                old = str(booking.get("room"))
                for room in self.rooms:
                    if str(room["room"]) == old:
                        room["occupied_by"] = None
                    if str(room["room"]) == destination:
                        room["occupied_by"] = booking.get("guest") or bid
                booking["room"] = destination
        return {"ok": True}


class RulesTests(unittest.TestCase):
    def test_room_size_and_step_free_rules(self):
        booking = {"room_type": "double", "step_free": True}
        self.assertTrue(room_suitable({"room": "103", "floor": 1, "type": "double"}, booking))
        self.assertTrue(room_suitable({"room": "105", "floor": 1, "type": "family"}, booking))
        self.assertFalse(room_suitable({"room": "101", "floor": 1, "type": "single"}, booking))
        self.assertFalse(room_suitable({"room": "203", "floor": 2, "type": "double"}, booking))

    def test_refund_and_safety_escalate(self):
        topics, escalate, _ = classify_message("I want my money back, please.")
        self.assertIn("refund", topics)
        self.assertTrue(escalate)
        topics, escalate, _ = classify_message("There are sparks from the wall socket.")
        self.assertIn("safety", topics)
        self.assertTrue(escalate)

    def test_ordinary_question_does_not_escalate(self):
        topics, escalate, _ = classify_message("Could you bring another pillow?")
        self.assertIn("question", topics)
        self.assertFalse(escalate)


class AgentTests(unittest.TestCase):
    def make_agent(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        api = FakeApi()
        agent = RoomTraceAgent(api, state_file=Path(tmp.name) / "state.json", use_ai=False)
        return agent, api

    def test_gemini_notice_plan_requests_json_content(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "candidates": [{
                        "content": {
                            "parts": [{"text": '{"summary":"Clean room","actions":[{"type":"clean","room":"204","reason":"inspection"}]}'}]
                        }
                    }]
                }

        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "test-key",
            "GEMINI_MODEL": "gemini-test",
            "GEMINI_BASE_URL": "https://example.test/v1beta",
        }, clear=False):
            agent = RoomTraceAgent(
                FakeApi(),
                state_file=Path(tmp.name) / "state.json",
                use_ai=True,
            )

        with patch("hotel_agent.requests.post", return_value=FakeResponse()) as post:
            plan = agent._ai_notice_plan("Clean room 204")

        self.assertEqual(plan["summary"], "Clean room")
        self.assertEqual(post.call_args.args[0], "https://example.test/v1beta/models/gemini-test:generateContent")
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "test-key")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")

    def test_arrival_gets_clean_suitable_room(self):
        agent, api = self.make_agent()
        agent.rooms = {
            "101": {"room": "101", "floor": 1, "type": "single", "occupied_by": None, "clean": True, "cleaner_inside": False},
            "103": {"room": "103", "floor": 1, "type": "double", "occupied_by": None, "clean": True, "cleaner_inside": False},
        }
        agent.bookings = {"B1": {"booking_id": "B1", "guest": "Guest One", "room_type": "double", "step_free": True, "status": "arrived"}}
        agent.state["arrived_booking_ids"] = ["B1"]
        agent.process_arrivals()
        self.assertEqual(api.actions, [("assign", {"booking_id": "B1", "room": "103"})])

    def test_inspection_notice_moves_guest_and_holds_rooms(self):
        agent, api = self.make_agent()
        api.rooms = [
            {"room": "104", "floor": 1, "type": "single", "occupied_by": "Guest A", "clean": False, "cleaner_inside": False},
            {"room": "404", "floor": 4, "type": "double", "occupied_by": "Guest B", "clean": False, "cleaner_inside": False},
            {"room": "101", "floor": 1, "type": "single", "occupied_by": None, "clean": True, "cleaner_inside": False},
            {"room": "203", "floor": 2, "type": "double", "occupied_by": None, "clean": True, "cleaner_inside": False},
        ]
        api.bookings = [
            {"booking_id": "BA", "guest": "Guest A", "room_type": "single", "step_free": False, "status": "checked_in", "room": "104"},
            {"booking_id": "BB", "guest": "Guest B", "room_type": "double", "step_free": False, "status": "checked_in", "room": "404"},
        ]
        agent.rooms = {str(r["room"]): r for r in api.rooms}
        agent.bookings = {b["booking_id"]: b for b in api.bookings}
        agent.hotel_time = "14:04"
        agent.hotel_minutes = 14 * 60 + 4
        notice = "A safety inspector is coming. Rooms 104 and 404 must be empty and clean at 17:03 and stay that way for one hour. Guests in those rooms need to be moved."
        agent.handle_notice("N1", notice, "14:04", {})
        self.assertEqual(agent.inspection_windows["104"]["start"], 17 * 60 + 3)
        self.assertEqual(agent.inspection_windows["104"]["end"], 18 * 60 + 3)
        self.assertEqual(agent.inspection_windows["404"]["end"], 18 * 60 + 3)
        assigns = [body for endpoint, body in api.actions if endpoint == "assign"]
        self.assertEqual(len(assigns), 2)
        self.assertNotIn("104", agent._choose_room("NEW", {"room_type": "single"}) or "")
        self.assertIn("104", agent._inspection_held_rooms())
        self.assertIn("404", agent._inspection_held_rooms())
        agent.schedule_cleaning()
        clean_rooms = {body["room"] for endpoint, body in api.actions if endpoint == "clean"}
        self.assertTrue({"104", "404"}.issubset(clean_rooms))

    def test_cleaning_never_starts_in_occupied_room(self):
        agent, api = self.make_agent()
        agent.rooms = {
            "101": {"room": "101", "floor": 1, "type": "single", "occupied_by": "Guest", "clean": False, "cleaner_inside": False},
            "102": {"room": "102", "floor": 1, "type": "single", "occupied_by": None, "clean": False, "cleaner_inside": False},
            "103": {"room": "103", "floor": 1, "type": "double", "occupied_by": None, "clean": False, "cleaner_inside": False},
        }
        agent.schedule_cleaning()
        self.assertEqual(len(api.actions), 2)
        self.assertNotIn(("clean", {"room": "101"}), api.actions)


if __name__ == "__main__":
    unittest.main()
