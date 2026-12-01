from __future__ import annotations

import asyncio
import math
import time
from typing import Any

from helpers import (
    LiveServer,
    connect_client,
    finalize_and_wait,
    get_events,
    get_state,
    new_id,
    submit_and_wait,
    unique_session,
    wait_for_event_type,
    wait_for_state,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _turns_by_id(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {turn["client_message_id"]: turn for turn in state["turns"]}


# AC-01: finalized user messages appear in durable history exactly once.
def test_ac01_ten_finalized_messages_exactly_once(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac01")
        expected_ids: list[str] = []
        async with connect_client(live_server, session_id) as (client, snapshot):
            assert snapshot["turns"] == []
            for index in range(5):
                message_id = new_id()
                expected_ids.append(message_id)
                await submit_and_wait(
                    client,
                    session_id,
                    message_id,
                    f"typed message {index}",
                    delay_ms=0,
                )
            for index in range(5):
                turn_id = new_id()
                expected_ids.append(turn_id)
                await finalize_and_wait(
                    client,
                    session_id,
                    turn_id,
                    f"final transcript {index}",
                    delay_ms=0,
                )

        state = get_state(live_server, session_id)
        ids = [turn["client_message_id"] for turn in state["turns"]]
        assert ids == expected_ids
        assert len(ids) == len(set(ids)) == 10
        assert all(turn["status"] == "acknowledged" for turn in state["turns"])
        origins = [turn["origin"] for turn in state["turns"]]
        assert origins.count("typed") == 5
        assert origins.count("transcript") == 5

    run(scenario())


# AC-02: provisional updates never enter durable conversation history.
def test_ac02_provisional_updates_are_not_durable(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac02")
        async with connect_client(live_server, session_id) as (client, _):
            for index in range(10):
                turn_id = new_id()
                await client.send(
                    "transcript_provisional",
                    session_id=session_id,
                    turn_id=turn_id,
                    text=f"provisional secret {index}",
                )
                await client.recv_until(
                    lambda message: message.get("type") == "provisional_recorded"
                    and message.get("turn_id") == turn_id
                )

        state = get_state(live_server, session_id)
        assert state["turns"] == []
        provisional_events = [
            event
            for event in state["events"]
            if event["type"] == "transcript_provisional_seen"
        ]
        assert len(provisional_events) == 10
        assert all(
            event["detail"] and event["detail"]["durable"] is False
            for event in provisional_events
        )
        # Provisional content must not be persisted, even in the event log.
        assert "provisional secret" not in str(provisional_events)

    run(scenario())


# AC-03: repeated finalization of the same turn creates no extra record.
def test_ac03_repeated_finalization_is_idempotent(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac03")
        expected_ids: list[str] = []
        async with connect_client(live_server, session_id) as (client, _):
            for index in range(10):
                turn_id = new_id()
                expected_ids.append(turn_id)
                for repeat in range(2):
                    await client.send(
                        "finalize_transcript",
                        session_id=session_id,
                        turn_id=turn_id,
                        text=f"final transcript {index}",
                        delay_ms=0,
                    )
                    accepted = await client.recv_until(
                        lambda message: message.get("type") == "message_accepted"
                        and message.get("turn", {}).get("client_message_id")
                        == turn_id
                    )
                    assert accepted["duplicate"] is (repeat == 1)
                response = await client.recv_until(
                    lambda message: message.get("type") == "response"
                    and message.get("client_message_id") == turn_id
                )
                await client.send(
                    "ack",
                    session_id=session_id,
                    response_id=response["response_id"],
                )
                await client.recv_until(
                    lambda message: message.get("type") == "ack_confirmed"
                    and message.get("response_id") == response["response_id"]
                )

        state = get_state(live_server, session_id)
        ids = [turn["client_message_id"] for turn in state["turns"]]
        assert ids == expected_ids
        assert len(ids) == 10
        duplicate_events = [
            event
            for event in state["events"]
            if event["type"] == "duplicate_submission"
        ]
        assert len(duplicate_events) == 10

    run(scenario())


# AC-04: accepted work continues after the client disconnects.
def test_ac04_work_continues_after_disconnect(live_server: LiveServer) -> None:
    async def scenario() -> None:
        completed = 0
        for trial in range(10):
            session_id = unique_session(f"ac04-{trial}")
            message_id = new_id()
            async with connect_client(live_server, session_id) as (client, _):
                await client.send(
                    "submit_message",
                    session_id=session_id,
                    message_id=message_id,
                    text=f"offline processing {trial}",
                    delay_ms=250,
                )
                await client.recv_until(
                    lambda message: message.get("type") == "message_accepted"
                    and message.get("turn", {}).get("client_message_id")
                    == message_id
                )
                # Close immediately after acceptance; no response is read.

            state = wait_for_state(
                live_server,
                session_id,
                lambda current: bool(current["turns"])
                and current["turns"][0]["response"] is not None,
                timeout=6,
            )
            turn = state["turns"][0]
            assert turn["client_message_id"] == message_id
            assert turn["status"] == "response_ready"
            assert turn["response"]["acknowledged"] is False
            completed += 1
        assert completed == 10

    run(scenario())


# AC-05: reconnect restores all finalized records in order.
def test_ac05_reconnect_restores_history_order(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac05")
        expected_ids: list[str] = []
        expected_texts: list[str] = []
        async with connect_client(live_server, session_id) as (client, _):
            for index in range(6):
                message_id = new_id()
                expected_ids.append(message_id)
                expected_texts.append(f"history message {index}")
                await submit_and_wait(
                    client,
                    session_id,
                    message_id,
                    expected_texts[-1],
                    delay_ms=0,
                )

        restored = 0
        for _trial in range(10):
            async with connect_client(live_server, session_id) as (client, snapshot):
                ids = [turn["client_message_id"] for turn in snapshot["turns"]]
                texts = [turn["user_text"] for turn in snapshot["turns"]]
                assert ids == expected_ids
                assert texts == expected_texts
                assert snapshot["pending_response_ids"] == []
                restored += 1
        assert restored == 10

    run(scenario())


# AC-06: responses persisted while disconnected are recovered after reconnect.
def test_ac06_pending_responses_recovered(live_server: LiveServer) -> None:
    async def scenario() -> None:
        recovered = 0
        for trial in range(10):
            session_id = unique_session(f"ac06-{trial}")
            message_id = new_id()
            async with connect_client(live_server, session_id) as (client, _):
                _, response = await submit_and_wait(
                    client,
                    session_id,
                    message_id,
                    f"pending response {trial}",
                    delay_ms=0,
                    acknowledge=False,
                )
                response_id = response["response_id"]

            pending_state = get_state(live_server, session_id)
            assert response_id in pending_state["pending_response_ids"]

            async with connect_client(live_server, session_id) as (client, snapshot):
                assert response_id in snapshot["pending_response_ids"]
                pending_turn = _turns_by_id(snapshot)[message_id]
                assert pending_turn["response"]["response_id"] == response_id
                delivered = await client.recv_until(
                    lambda message: message.get("type") == "response"
                    and message.get("response_id") == response_id
                )
                assert delivered["client_message_id"] == message_id
                await client.send(
                    "ack", session_id=session_id, response_id=response_id
                )
                await client.recv_until(
                    lambda message: message.get("type") == "ack_confirmed"
                    and message.get("response_id") == response_id
                )

            final_state = get_state(live_server, session_id)
            assert final_state["pending_response_ids"] == []
            assert _turns_by_id(final_state)[message_id]["response"]["acknowledged"]
            recovered += 1
        assert recovered == 10

    run(scenario())


# AC-07: replaying the same outgoing message ID creates one logical request.
def test_ac07_duplicate_submission_deduplicated(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac07")
        message_id = new_id()
        async with connect_client(live_server, session_id) as (client, _):
            for replay in range(10):
                await client.send(
                    "submit_message",
                    session_id=session_id,
                    message_id=message_id,
                    text="one logical request",
                    delay_ms=0,
                )
                accepted = await client.recv_until(
                    lambda message: message.get("type") == "message_accepted"
                    and message.get("turn", {}).get("client_message_id")
                    == message_id
                )
                assert accepted["duplicate"] is (replay > 0)
            response = await client.recv_until(
                lambda message: message.get("type") == "response"
                and message.get("client_message_id") == message_id
            )
            # Replay again after completion.
            await client.send(
                "submit_message",
                session_id=session_id,
                message_id=message_id,
                text="one logical request",
                delay_ms=0,
            )
            accepted = await client.recv_until(
                lambda message: message.get("type") == "message_accepted"
                and message.get("turn", {}).get("client_message_id")
                == message_id
            )
            assert accepted["duplicate"] is True
            await client.send(
                "ack",
                session_id=session_id,
                response_id=response["response_id"],
            )
            await client.recv_until(
                lambda message: message.get("type") == "ack_confirmed"
                and message.get("response_id") == response["response_id"]
            )

        state = get_state(live_server, session_id)
        assert len(state["turns"]) == 1
        assert state["turns"][0]["client_message_id"] == message_id
        duplicate_events = [
            event
            for event in state["events"]
            if event["type"] == "duplicate_submission"
        ]
        assert len(duplicate_events) == 10  # replays 2..10 plus post-completion replay

    run(scenario())


# Failure scenario 1: disconnect before learning acceptance, retry the same ID.
def test_disconnect_before_acceptance_retries_same_id(
    live_server: LiveServer,
) -> None:
    async def scenario() -> None:
        session_id = unique_session("before")
        message_id = new_id()
        async with connect_client(live_server, session_id) as (client, _):
            await client.send(
                "submit_message",
                session_id=session_id,
                message_id=message_id,
                text="uncertain acceptance",
                delay_ms=0,
            )
            # Do not read the acceptance; close immediately.

        async with connect_client(live_server, session_id) as (client, _):
            await client.send(
                "submit_message",
                session_id=session_id,
                message_id=message_id,
                text="uncertain acceptance",
                delay_ms=0,
            )
            await client.recv_until(
                lambda message: message.get("type") == "message_accepted"
                and message.get("turn", {}).get("client_message_id") == message_id
            )
            await client.recv_until(
                lambda message: message.get("type") == "response"
                and message.get("client_message_id") == message_id
            )

        state = get_state(live_server, session_id)
        assert len(state["turns"]) == 1
        assert state["turns"][0]["client_message_id"] == message_id

    run(scenario())


# AC-08: a lost ACK triggers retry; stable response ID prevents a duplicate.
def test_ac08_lost_ack_retry_and_dedupe(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac08")
        message_id = new_id()
        async with connect_client(live_server, session_id) as (client, _):
            await client.send(
                "submit_message",
                session_id=session_id,
                message_id=message_id,
                text="ack will be dropped",
                delay_ms=0,
            )
            await client.recv_until(
                lambda message: message.get("type") == "message_accepted"
                and message.get("turn", {}).get("client_message_id") == message_id
            )
            first = await client.recv_until(
                lambda message: message.get("type") == "response"
                and message.get("client_message_id") == message_id
            )
            # Deliberately do not acknowledge; wait for the server retry.
            second = await client.recv_until(
                lambda message: message.get("type") == "response"
                and message.get("response_id") == first["response_id"]
                and message.get("delivery_attempt", 0) > first["delivery_attempt"],
                timeout=6,
            )
            assert second["response_id"] == first["response_id"]

            state = get_state(live_server, session_id)
            turn = _turns_by_id(state)[message_id]
            assert turn["response"]["acknowledged"] is False
            assert turn["response"]["delivery_attempts"] >= 2

            # Client-side dedupe is keyed by response_id, so only one logical
            # response exists even though delivery happens more than once.
            unique_response_ids = {first["response_id"], second["response_id"]}
            assert len(unique_response_ids) == 1

            await client.send(
                "ack", session_id=session_id, response_id=first["response_id"]
            )
            await client.recv_until(
                lambda message: message.get("type") == "ack_confirmed"
                and message.get("response_id") == first["response_id"]
            )

        final_state = get_state(live_server, session_id)
        assert _turns_by_id(final_state)[message_id]["response"]["acknowledged"]

    run(scenario())


# AC-09: three concurrent requests retain independent identity and terminal state.
def test_ac09_three_concurrent_requests(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac09")
        specs = {"A": 600, "B": 150, "C": 350}
        message_ids = {label: new_id() for label in specs}
        async with connect_client(live_server, session_id) as (client, _):
            for label, delay in specs.items():
                await client.send(
                    "submit_message",
                    session_id=session_id,
                    message_id=message_ids[label],
                    text=f"concurrent {label}",
                    delay_ms=delay,
                )

            accepted_ids: set[str] = set()
            while len(accepted_ids) < 3:
                message = await client.recv_until(
                    lambda candidate: candidate.get("type") == "message_accepted"
                    and candidate.get("turn", {}).get("client_message_id")
                    in message_ids.values()
                )
                accepted_ids.add(message["turn"]["client_message_id"])
            assert accepted_ids == set(message_ids.values())

            responses: dict[str, dict[str, Any]] = {}
            completion_order: list[str] = []
            while len(responses) < 3:
                message = await client.recv_until(
                    lambda candidate: candidate.get("type") == "response"
                    and candidate.get("client_message_id") in message_ids.values()
                )
                label = next(
                    key
                    for key, value in message_ids.items()
                    if value == message["client_message_id"]
                )
                if label not in responses:
                    responses[label] = message
                    completion_order.append(label)

            assert set(responses) == set(specs)
            for label, message in responses.items():
                assert message["client_message_id"] == message_ids[label]
                assert message_ids[label][:8] in message["text"]
                assert f"concurrent {label}"[:120] in message["text"]
            # Differing delays make completion order differ from submit order.
            assert completion_order.index("B") < completion_order.index("A")

            state = get_state(live_server, session_id)
            turns = _turns_by_id(state)
            assert set(turns) == set(message_ids.values())
            for label, message_id in message_ids.items():
                assert turns[message_id]["response"]["response_id"] == (
                    responses[label]["response_id"]
                )
                assert turns[message_id]["status"] == "response_ready"
                assert turns[message_id]["response"]["acknowledged"] is False

    run(scenario())


# AC-11: only an explicit matching ACK marks a response acknowledged.
def test_ac11_only_matching_ack_marks_acknowledged(
    live_server: LiveServer,
) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac11")
        message_id = new_id()
        async with connect_client(live_server, session_id) as (client, _):
            await client.send(
                "submit_message",
                session_id=session_id,
                message_id=message_id,
                text="ack semantics",
                delay_ms=0,
            )
            await client.recv_until(
                lambda message: message.get("type") == "message_accepted"
                and message.get("turn", {}).get("client_message_id") == message_id
            )
            response = await client.recv_until(
                lambda message: message.get("type") == "response"
                and message.get("client_message_id") == message_id
            )

            await asyncio.sleep(1.4)  # allow at least one retry send
            state = get_state(live_server, session_id)
            turn = _turns_by_id(state)[message_id]
            assert turn["response"]["acknowledged"] is False
            assert turn["response"]["delivery_attempts"] >= 2

            wrong_id = new_id()
            await client.send("ack", session_id=session_id, response_id=wrong_id)
            rejected = await client.recv_until(
                lambda message: message.get("type") == "ack_rejected"
                and message.get("response_id") == wrong_id
            )
            assert "no matching response" in rejected["reason"]

            still_unacked = get_state(live_server, session_id)
            assert _turns_by_id(still_unacked)[message_id]["response"][
                "acknowledged"
            ] is False

            await client.send(
                "ack", session_id=session_id, response_id=response["response_id"]
            )
            await client.recv_until(
                lambda message: message.get("type") == "ack_confirmed"
                and message.get("response_id") == response["response_id"]
            )

        final_state = get_state(live_server, session_id)
        final_turn = _turns_by_id(final_state)[message_id]
        assert final_turn["response"]["acknowledged"] is True
        assert final_turn["status"] == "acknowledged"
        events = get_events(live_server, session_id)
        assert sum(event["type"] == "ack_applied" for event in events) == 1
        assert sum(event["type"] == "ack_rejected" for event in events) == 1

    run(scenario())


# AC-12: lifecycle events make the disconnect/reconnect path traceable.
def test_ac12_event_traceability(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac12")
        message_id = new_id()
        async with connect_client(live_server, session_id) as (client, _):
            await client.send(
                "submit_message",
                session_id=session_id,
                message_id=message_id,
                text="trace this lifecycle",
                delay_ms=0,
            )
            await client.recv_until(
                lambda message: message.get("type") == "message_accepted"
                and message.get("turn", {}).get("client_message_id") == message_id
            )
            response = await client.recv_until(
                lambda message: message.get("type") == "response"
                and message.get("client_message_id") == message_id
            )
            # Leave unacknowledged, then disconnect.

        wait_for_event_type(live_server, session_id, "client_disconnected")

        async with connect_client(live_server, session_id) as (client, snapshot):
            assert response["response_id"] in snapshot["pending_response_ids"]
            await client.recv_until(
                lambda message: message.get("type") == "response"
                and message.get("response_id") == response["response_id"]
            )
            await client.send(
                "ack",
                session_id=session_id,
                response_id=response["response_id"],
            )
            await client.recv_until(
                lambda message: message.get("type") == "ack_confirmed"
                and message.get("response_id") == response["response_id"]
            )

        state = wait_for_event_type(
            live_server, session_id, "client_disconnected", count=2, timeout=6
        )
        event_types = {event["type"] for event in state["events"]}
        required = {
            "client_connected",
            "client_reconnected",
            "message_accepted",
            "processing_started",
            "response_persisted",
            "delivery_attempt",
            "delivery_sent",
            "session_restored",
            "client_disconnected",
            "ack_received",
            "ack_applied",
        }
        assert required <= event_types
        for event in state["events"]:
            assert isinstance(event["id"], int)
            assert isinstance(event["ts"], str) and event["ts"].endswith("Z")
            assert isinstance(event["type"], str) and event["type"]

        # Persistence must be recorded before any delivery attempt.
        persisted_index = next(
            index
            for index, event in enumerate(state["events"])
            if event["type"] == "response_persisted"
        )
        delivery_index = next(
            index
            for index, event in enumerate(state["events"])
            if event["type"] == "delivery_attempt"
        )
        assert persisted_index < delivery_index

    run(scenario())


# AC-10: reconnect-to-restored-state latency over ten local trials.
def test_ac10_reconnect_restore_latency(live_server: LiveServer) -> None:
    async def scenario() -> None:
        session_id = unique_session("ac10")
        expected_ids: list[str] = []
        async with connect_client(live_server, session_id) as (client, _):
            for index in range(20):
                message_id = new_id()
                expected_ids.append(message_id)
                await submit_and_wait(
                    client,
                    session_id,
                    message_id,
                    f"latency history {index}",
                    delay_ms=0,
                )

        timings_ms: list[float] = []
        for _trial in range(10):
            started = time.perf_counter()
            async with connect_client(live_server, session_id) as (client, snapshot):
                elapsed_ms = (time.perf_counter() - started) * 1000
                assert [turn["client_message_id"] for turn in snapshot["turns"]] == (
                    expected_ids
                )
                assert snapshot["pending_response_ids"] == []
                timings_ms.append(elapsed_ms)

        ordered = sorted(timings_ms)
        p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
        print(
            "\nAC-10 reconnect_ms=",
            [round(value, 2) for value in timings_ms],
            "p95=",
            round(p95, 2),
        )
        assert p95 <= 1500.0

    run(scenario())


# Input validation and malformed-frame handling.
def test_validation_rejects_bad_input_and_connection_survives(
    live_server: LiveServer,
) -> None:
    async def scenario() -> None:
        session_id = unique_session("valid")
        async with connect_client(live_server, session_id) as (client, _):
            await client.send(
                "submit_message",
                session_id=session_id,
                message_id="bad",
                text="too short an id",
                delay_ms=0,
            )
            error = await client.recv_until(
                lambda message: message.get("type") == "error"
            )
            assert error["code"] == "invalid_id"

            await client.send(
                "submit_message",
                session_id=session_id,
                message_id=new_id(),
                text="x" * 1001,
                delay_ms=0,
            )
            error = await client.recv_until(
                lambda message: message.get("type") == "error"
            )
            assert error["code"] == "invalid_text"

            await client.send(
                "submit_message",
                session_id=unique_session("other"),
                message_id=new_id(),
                text="wrong session",
                delay_ms=0,
            )
            error = await client.recv_until(
                lambda message: message.get("type") == "error"
            )
            assert error["code"] == "session_mismatch"

            await client.websocket.send("this is not json")
            error = await client.recv_until(
                lambda message: message.get("type") == "error"
            )
            assert error["code"] == "invalid_json"

            await client.send("unknown_message")
            error = await client.recv_until(
                lambda message: message.get("type") == "error"
            )
            assert error["code"] == "unknown_type"

            message_id = new_id()
            await submit_and_wait(
                client,
                session_id,
                message_id,
                "valid after errors",
                delay_ms=0,
            )

        state = get_state(live_server, session_id)
        assert len(state["turns"]) == 1
        assert state["turns"][0]["client_message_id"] == message_id

    run(scenario())
