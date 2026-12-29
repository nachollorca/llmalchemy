"""One disposable Python interpreter and SQLite workspace per agent run."""

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager, suppress
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import URL, create_engine, event
from sqlalchemy.orm import Session

from .code import _capture
from .database import _enable_foreign_keys, mapped_classes
from .tools import Tool

_MAX_FRAME = 4 * 1024 * 1024


def _send(sock, value):
    data = json.dumps(value).encode()
    if len(data) > _MAX_FRAME:
        raise ValueError("Worker message exceeds 4 MiB")
    sock.sendall(len(data).to_bytes(4) + data)


def _receive(sock, deadline=None):
    def read(size):
        data = bytearray()
        while len(data) < size:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                sock.settimeout(remaining)
            part = sock.recv(size - len(data))
            if not part:
                raise RuntimeError("Agent worker exited unexpectedly")
            data.extend(part)
        return data

    size = int.from_bytes(read(4))
    if not 0 < size <= _MAX_FRAME:
        raise ValueError("Invalid worker message size")
    return json.loads(read(size))


def _engine(path, foreign_keys):
    engine = create_engine(URL.create("sqlite", database=str(path)))
    if foreign_keys:
        event.listen(engine, "connect", _enable_foreign_keys)
    return engine


def _proxy(sock, session, name, short, full):
    def call(*args, **kwargs):
        def pack(value):
            return [True, None] if value is session else [False, value]

        _send(sock, ["tool", name, list(map(pack, args)), {k: pack(v) for k, v in kwargs.items()}])
        ok, result = _receive(sock)
        if not ok:
            raise RuntimeError(result)
        return result

    call.__name__ = name
    return Tool(call, name, short, full)


def main():
    """Child entry point. The control socket is independent of stdout and stderr."""
    from .agent import _init_namespace

    with socket.socket(fileno=int(sys.argv[1])) as sock:
        path, fk, module, name, modules, tables, specs = _receive(sock)
        base = getattr(import_module(module), name)
        for model_module in modules:
            import_module(model_module)
        engine = _engine(path, fk)
        # Standalone association tables may be registered outside the model modules.
        missing = set(tables).difference(base.metadata.tables)
        if missing:
            base.metadata.reflect(bind=engine, only=missing)
        with Session(engine) as session:
            tools = [_proxy(sock, session, *spec) for spec in specs]
            namespace = _init_namespace(session, base, tools)
            _send(sock, "ready")
            while True:
                source = _receive(sock)
                _send(sock, ["result", _capture(source, namespace)])


def _call_tool(sock, tools, engine, name, args, kwargs):
    # Never unpickle worker-controlled data. Only registered functions may be called.
    try:
        with Session(engine) as session:

            def unpack(pair):
                is_session, value = pair
                return session if is_session else value

            result = tools[name](*map(unpack, args), **{k: unpack(v) for k, v in kwargs.items()})
            _send(sock, [True, result])
    except Exception as exc:
        _send(sock, [False, f"{type(exc).__name__}: {exc}"])


def _pending_changes(session, db):
    if session.new or session.dirty or session.deleted or session.in_nested_transaction():
        return True
    if not db.in_transaction:
        return False

    # SQLite can back up a reader, but returns BUSY for its own write transaction.
    # Stop after one page, before sqlite3 retries BUSY or copies the entire database.
    def probe(status, remaining, total):
        raise StopIteration(status)

    with closing(sqlite3.connect(":memory:")) as scratch:
        # ROLLBACK affects attached databases too, not just main.
        for _, name, _ in db.execute("PRAGMA database_list").fetchall():
            try:
                db.backup(scratch, name=name, pages=1, progress=probe)
            except StopIteration as result:
                if result.value not in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE):
                    return True
    return False


@contextmanager
def _database(session):
    """Use a journaled copy for memory databases so even SIGKILL preserves commits."""
    if session.get_bind().dialect.name != "sqlite":
        raise ValueError("Agent execution requires a dedicated SQLite session")
    db = session.connection().connection.driver_connection
    if _pending_changes(session, db):
        raise ValueError("Commit or roll back pending changes before running the agent")
    fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
    filename = db.execute("PRAGMA database_list").fetchone()[2]
    if filename:
        if db.in_transaction:
            session.rollback()  # Release the snapshot's read lock before the worker writes.
        try:
            yield filename, fk
        finally:
            session.expire_all()
        return
    schema = "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
    with TemporaryDirectory() as directory:
        path = str(Path(directory) / "run.sqlite")
        with closing(sqlite3.connect(path)) as copy:
            db.backup(copy)
        changes = db.total_changes
        try:
            yield path, fk
        finally:
            if db.total_changes != changes or _pending_changes(session, db):
                raise RuntimeError(
                    "Original database modified during agent execution; worker changes discarded"
                )
            with closing(sqlite3.connect(f"{Path(path).as_uri()}?mode=rw", uri=True)) as copy:
                copy.execute("PRAGMA trusted_schema=OFF")
                if (
                    copy.execute("PRAGMA quick_check").fetchone() != ("ok",)
                    or copy.execute(schema).fetchall() != db.execute(schema).fetchall()
                ):
                    raise RuntimeError("Invalid worker database; original left unchanged")
                # Backup needs an idle destination. Restore the driver's transaction
                # even for autocommit=False, where db.rollback() immediately opens one.
                reader = db.in_transaction
                if reader:
                    db.execute("ROLLBACK")
                try:
                    copy.backup(db)
                finally:
                    if reader:
                        db.execute("BEGIN")
            session.expire_all()


@contextmanager
def worker(session, base, tools, timeout):
    """Start on first execution. Return None on timeout only after reaping the worker."""
    with ExitStack() as stack:
        send_block = None

        def execute(source: str) -> str | None:
            nonlocal send_block
            if send_block is None:
                send_block = stack.enter_context(_process(session, base, tools, timeout))
            try:
                return send_block(source)
            except TimeoutError:
                stack.close()
                return None

        yield execute


@contextmanager
def _process(session, base, tools, timeout):
    if base.__module__ == "__main__" or "<locals>" in base.__qualname__:
        raise ValueError("Define the ORM base in an importable module, not __main__ or a function")
    functions = {t.name: t.fn for t in tools}
    specs = [(t.name, t.short_description, t.full_description) for t in tools]
    modules = sorted({cls.__module__ for cls in mapped_classes(base)})
    parent, child = socket.socketpair()
    with parent, child, _database(session) as (path, fk):
        engine = _engine(path, fk)
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from llmalchemy._worker import main; main()",
                str(child.fileno()),
            ],
            pass_fds=(child.fileno(),),
            env={"PYTHONPATH": os.pathsep.join(sys.path)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        child.close()

        def execute(source):
            deadline = time.monotonic() + timeout
            parent.settimeout(timeout)
            _send(parent, source)
            while True:
                kind, *args = _receive(parent, deadline)
                if kind == "result" and len(args) == 1 and isinstance(args[0], str):
                    return args[0]
                if kind != "tool" or len(args) != 3:
                    raise ValueError("Invalid worker response")
                _call_tool(parent, functions, engine, *args)

        try:
            parent.settimeout(30)
            tables = list(base.metadata.tables)
            _send(parent, [path, fk, base.__module__, base.__name__, modules, tables, specs])
            if _receive(parent, time.monotonic() + 30) != "ready":
                raise RuntimeError("Worker initialization failed")
            yield execute
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            engine.dispose()
