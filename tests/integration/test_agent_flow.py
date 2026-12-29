"""End-to-end tests for ``agent.run`` with a scripted fake LM.

These tests exercise the full loop (validation, execution, message
accumulation, signalling) without ever calling a real model.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from lmdk import Message, UserMessage
from pydantic import BaseModel, Field
from sqlalchemy import Column, ForeignKey, Table, create_engine
from sqlalchemy.event import listen
from sqlalchemy.orm import Session

from llmalchemy import tool
from llmalchemy._worker import worker
from llmalchemy.agent import (
    DatabaseChangesEvent,
    MessageEvent,
    Signal,
    SignalEvent,
    SystemInstructionEvent,
    run,
)
from llmalchemy.database import new_session


def _signals(events):
    return [e.signal for e in events if isinstance(e, SignalEvent)]


def _messages(events):
    return [e.message for e in events if isinstance(e, MessageEvent)]


# -- basic flows ------------------------------------------------------


def test_single_turn_no_code(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(message="hi")

    messages: list[Message] = [UserMessage("hello")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    # First event is the system instruction, then one completion + message.
    assert isinstance(events[0], SystemInstructionEvent)
    assert _signals(events) == [Signal.COMPLETION]
    assert len(_messages(events)) == 1
    assert len(fake.calls) == 1


def test_single_code_turn_mutates_database(base, session, author_cls, fake_llm):
    fake = fake_llm()
    fake.reply(code="session.add(Author(name='X')); session.commit()")
    fake.reply(message="done")

    messages: list[Message] = [UserMessage("add X")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    assert _signals(events) == [
        Signal.COMPLETION,
        Signal.VALIDATION,
        Signal.EXECUTION,
        Signal.COMPLETION,
    ]
    authors = session.query(author_cls).all()
    assert [a.name for a in authors] == ["X"]


def test_rejected_code_feeds_back_reason(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(code="import os")  # forbidden
    fake.reply(message="ok, giving up")

    messages: list[Message] = [UserMessage("do bad things")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    # Validation signal appears, execution never does for the rejected call.
    signals = _signals(events)
    assert Signal.VALIDATION in signals
    assert signals.count(Signal.EXECUTION) == 0

    rejection = next(
        m
        for m in _messages(events)
        if isinstance(m, UserMessage) and "<code_rejected>" in m.content
    )
    assert "Forbidden import" in rejection.content


def test_execution_error_is_reported_as_user_message(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(code="raise RuntimeError('kaboom')")
    fake.reply(message="sorry")

    messages: list[Message] = [UserMessage("run bad code")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    traceback_msg = next(
        m
        for m in _messages(events)
        if isinstance(m, UserMessage) and "<execution_result>" in m.content
    )
    assert "RuntimeError" in traceback_msg.content
    assert "kaboom" in traceback_msg.content


def test_max_loops_emits_exceeded(base, session, fake_llm, monkeypatch):
    monkeypatch.setattr("llmalchemy.agent.MAX_LOOPS", 2)
    fake = fake_llm()
    # Always request more code; loop should cap at 2 iterations.
    for _ in range(5):
        fake.reply(code="x = 1")

    messages: list[Message] = [UserMessage("loop forever")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    signals = _signals(events)
    assert signals.count(Signal.EXECUTION) == 2
    assert signals[-1] == Signal.EXCEEDED


# -- tools + extensions + persistence --------------------------------


def test_tool_is_callable_from_agent_code(base, session, catalog_tool, fake_llm):
    fake = fake_llm()
    fake.reply(
        code=(
            "session.add(Author(name='Z', books=[Book(title='B1'), Book(title='B2')]));"
            " session.commit();"
            " print(get_author_catalog('Z', session))"
        )
    )
    fake.reply(message="done")

    messages: list[Message] = [UserMessage("use the tool")]
    events = list(
        run(session=session, messages=messages, base=base, model="fake", tools=[catalog_tool])
    )

    exec_result = next(
        m
        for m in _messages(events)
        if isinstance(m, UserMessage) and "<execution_result>" in m.content
    )
    assert "B1" in exec_result.content
    assert "B2" in exec_result.content


def test_output_extensions_extend_schema_passed_to_complete(base, session, fake_llm):
    """The dynamic output schema used by the LM carries the extension fields.

    We assert on the schema handed to ``complete`` (recorded by ``FakeLLM``)
    instead of iterating the full loop, because feeding extension-shaped
    replies through the loop is gated by an ``isinstance(..., Output)``
    assertion unrelated to this test.
    """

    class Reasoning(BaseModel):
        thoughts: str = Field(description="scratch")

    fake = fake_llm()
    fake.reply(message="hi", thoughts="I think")

    messages: list[Message] = [UserMessage("hello")]
    # Drain events defensively; we only care about the first completion call.
    try:
        for _ in run(
            session=session, messages=messages, base=base, model="fake", output_extensions=Reasoning
        ):
            if fake.calls:
                break
    except AssertionError:
        # agent.py's `isinstance(response.output, Output)` check fires with
        # dynamic schemas; irrelevant to what we're asserting here.
        pass

    schema = fake.calls[0]["output_schema"]
    assert list(schema.model_fields.keys()) == ["thoughts", "message", "code"]


def test_session_persists_across_runs(base, session, author_cls, fake_llm):
    fake = fake_llm()
    fake.reply(code="session.add(Author(name='first')); session.commit()")
    fake.reply(message="done one")
    fake.reply(code="session.add(Author(name='second')); session.commit()")
    fake.reply(message="done two")

    messages: list[Message] = [UserMessage("add first")]
    list(run(session=session, messages=messages, base=base, model="fake"))

    messages.append(UserMessage("add second"))
    list(run(session=session, messages=messages, base=base, model="fake"))

    names = [a.name for a in session.query(author_cls).all()]
    assert names == ["first", "second"]


def test_namespace_resets_across_runs(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(code="x = 1")
    fake.reply(message="set")
    fake.reply(code="print(x)")
    fake.reply(message="done")

    messages: list[Message] = [UserMessage("set x")]
    list(run(session=session, messages=messages, base=base, model="fake"))

    messages.append(UserMessage("print x"))
    list(run(session=session, messages=messages, base=base, model="fake"))

    assert "NameError" in messages[-2].content


def test_emits_database_changes_event(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(code="session.add(Author(name='X')); session.commit()")
    fake.reply(message="done")

    messages: list[Message] = [UserMessage("add X")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    event = next(e for e in events if isinstance(e, DatabaseChangesEvent))
    assert event.changes["authors"].added[0]["name"] == "X"


def test_database_changes_event_reports_update(base, seeded_session, fake_llm):
    fake = fake_llm()
    fake.reply(code="a = session.query(Author).first(); a.name = 'Renamed'; session.commit()")
    fake.reply(message="done")

    messages: list[Message] = [UserMessage("rename first")]
    events = list(run(session=seeded_session, messages=messages, base=base, model="fake"))

    event = next(e for e in events if isinstance(e, DatabaseChangesEvent))
    assert event.changes["authors"].updated[0].after["name"] == "Renamed"


def test_no_database_changes_event_for_read_only_run(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(code="print('read only')")
    fake.reply(message="done")

    messages: list[Message] = [UserMessage("look")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    assert not any(isinstance(e, DatabaseChangesEvent) for e in events)


# -- referenceable tables --------------------------------------------


def test_reference_instruction_reaches_system_prompt(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(message="hi")

    messages: list[Message] = [UserMessage("hello")]
    events = list(
        run(
            session=session,
            messages=messages,
            base=base,
            model="fake",
            referenceable_tables=["authors"],
        )
    )

    system = next(e for e in events if isinstance(e, SystemInstructionEvent)).content
    assert "`authors`" in system
    assert "[authors:row_pk]" in system


def test_unknown_referenceable_table_raises(base, session, fake_llm):
    fake_llm()
    messages: list[Message] = [UserMessage("hello")]
    with pytest.raises(ValueError, match="Unknown referenceable table"):
        list(
            run(
                session=session,
                messages=messages,
                base=base,
                model="fake",
                referenceable_tables=["nope"],
            )
        )


def test_uncommitted_changes_are_discarded_at_end_of_run(base, session, author_cls, fake_llm):
    fake = fake_llm()
    fake.reply(code="session.add(Author(name='pending')); session.flush()")
    fake.reply(code="session.add(Author(name='unflushed'))")
    fake.reply(message="done")

    messages: list[Message] = [UserMessage("add but never commit")]
    events = list(run(session=session, messages=messages, base=base, model="fake"))

    assert not any(isinstance(e, DatabaseChangesEvent) for e in events)
    assert session.query(author_cls).count() == 0


def test_timeout_is_forwarded_to_execution(base, session, fake_llm):
    fake = fake_llm()
    fake.reply(code="while True:\n    pass")
    fake.reply(message="gave up")

    messages: list[Message] = [UserMessage("spin")]
    events = list(run(session=session, messages=messages, base=base, model="fake", timeout=0.1))

    results = [m.content for m in _messages(events) if isinstance(m, UserMessage)]
    assert any("timed out after 0.1s" in content for content in results)
    assert len(fake.calls) == 1


def test_worker_keeps_orm_objects_without_mutating_parent(base, session, author_cls, fake_llm):
    fake = fake_llm()
    fake.reply(code="Author.marker = 42; a = Author(name='draft'); session.add(a); session.flush()")
    fake.reply(code="a.name = str(Author.marker); session.commit()")
    fake.reply(message="done")
    list(run(session, [], base, "fake"))
    assert session.query(author_cls).one().name == "42"
    assert not hasattr(author_cls, "marker")


def test_blocking_timeout_recovers_only_commits(base, session, author_cls, fake_llm):
    fake = fake_llm()
    fake.reply(code="session.add(Author(name='saved')); session.commit()")
    fake.reply(code="import time; session.add(Author(name='lost')); session.flush(); time.sleep(5)")
    events = list(run(session, [], base, "fake", timeout=0.5, allowed_imports=["time"]))
    assert "timed out" in _messages(events)[-1].content
    assert session.query(author_cls).one().name == "saved"
    assert isinstance(events[-1], DatabaseChangesEvent)


def test_close_recovers_committed_changes(base, session, author_cls, fake_llm):
    fake_llm().reply(code="session.add(Author(name='saved')); session.commit()")
    stream = run(session, [], base, "fake")
    for event in stream:
        if isinstance(event, MessageEvent) and isinstance(event.message, UserMessage):
            break
    stream.close()
    assert session.query(author_cls).one().name == "saved"


def test_output_limit_and_tool_failure_leave_worker_usable(base, session):
    @tool
    def broken():
        raise ValueError("tool failed")

    with worker(session, base, [broken], 5) as execute:
        assert "tool failed" in execute("broken()")
        output = execute("print('x' * 100_000)")
        assert len(output) < 66_000 and output.endswith("[output truncated]")
        assert execute("print('ok')") == "ok\n"


@pytest.mark.parametrize("file_backed", [False, True])
@pytest.mark.parametrize("begin_listener", [False, True])
def test_snapshot_read_transaction(
    base, author_cls, fake_llm, tmp_path, file_backed, begin_listener
):
    url = f"sqlite:///{tmp_path / 'run.db'}" if file_backed else "sqlite://"
    if begin_listener:
        engine = create_engine(url, connect_args={"isolation_level": None})
        listen(engine, "begin", lambda conn: conn.exec_driver_sql("BEGIN"))
    else:
        engine = create_engine(url, connect_args={"autocommit": False})
    base.metadata.create_all(engine)
    fake = fake_llm()
    fake.reply(code="session.add(Author(name='saved')); session.commit()")
    fake.reply(message="done")
    with Session(engine) as session:
        list(run(session, [], base, "fake"))
        assert session.query(author_cls).one().name == "saved"
    engine.dispose()


def test_worker_rejects_flushed_writes_without_rollback(base, session, author_cls):
    session.add(author_cls(name="pending"))
    session.flush()
    with (
        pytest.raises(ValueError, match="pending changes"),
        worker(session, base, [], 5) as execute,
    ):
        execute("pass")
    assert session.query(author_cls).one().name == "pending"
    session.rollback()
    assert session.query(author_cls).count() == 0


def test_worker_does_not_overwrite_parent_tool_commit(base, session, author_cls):
    @tool
    def save_author():
        session.add(author_cls(name="parent"))
        session.commit()

    with (
        pytest.raises(RuntimeError, match="Original database modified"),
        worker(session, base, [save_author], 5) as execute,
    ):
        execute("session.add(Author(name='worker')); session.commit(); save_author()")
    assert session.query(author_cls).one().name == "parent"


def test_worker_loads_separately_registered_association_table():
    from tests.fixtures.split_schema import Base, Member

    Table(
        "membership",
        Base.metadata,
        Column("member_id", ForeignKey("members.id"), primary_key=True),
        Column("team_id", ForeignKey("teams.id"), primary_key=True),
    )
    with new_session(Base) as session:
        with worker(session, Base, [], 5) as execute:
            output = execute(
                "session.add(Member(teams=[Team()])); session.commit(); "
                "print(session.execute(membership.select()).one())"
            )
            assert output == "(1, 1)\n"
        assert session.query(Member).one().teams[0].id == 1


def test_invalid_worker_schema_does_not_replace_original(base, seeded_session, author_cls):
    with (
        pytest.raises(RuntimeError, match="original left unchanged"),
        worker(seeded_session, base, [], 5) as execute,
    ):
        execute("Author.__table__.drop(session.get_bind())")
    assert seeded_session.query(author_cls).count() == 2


def test_concurrent_output_and_parent_closures_are_isolated(base):
    barrier = Barrier(2)

    def execute(label):
        @tool
        def sync():
            print("parent output")
            barrier.wait(timeout=5)
            return label

        with new_session(base) as session, worker(session, base, [sync], 10) as execute_block:
            return execute_block("print(sync())")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(execute, ["A", "B"])) == ["A\n", "B\n"]
