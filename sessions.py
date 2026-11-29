"""
Terminal sessions on the lab's HPC machines, held by the server so that work goes on with the
browser closed, and the browser can come back to it.

A session is one SSH connection to an allowed machine, with a terminal (a pty) on it. Its output is
kept (the last ``SCROLLBACK`` bytes) and sent again when a browser attaches, so reopening the page
shows where things stand. One browser at a time is attached; a second takes over from the first.

Logging in happens in the terminal, as in any SSH client: the password, or each question of a
keyboard-interactive login (a one-time code, for example), is asked there, typed by the member,
passed to the machine and not kept. No private key is used or stored, and no SSH agent.

Nothing here starts a process on this server: the only thing a member's keystrokes reach is the
remote machine. With ``tmux`` on (the default), the work is started inside tmux on the machine, so it
outlives this session as well (a restart of this service, say); attaching again reattaches it.
"""
import asyncio
import json
import socket
import time
import uuid
from typing import Dict, List, Optional

import asyncssh

import netpolicy

SCROLLBACK = 1024 * 1024                # bytes of output kept while away (about 12,000 lines), sent again on return
ASK_TIMEOUT = 300                       # seconds to type a password or code before giving up
FAILED_LOGINS = 5                       # failed logins a member may have within FAILED_WINDOW, then a pause
FAILED_WINDOW = 600                     # seconds
MAX_TRIES = 3                           # wrong answers before the login is given up
CONNECT_TIMEOUT = 20                    # seconds for the machine to answer at all
LOGIN_TIMEOUT = 600                     # seconds to log in once it has: typing a password and a code takes a while

# On the machine: tmux when it has it (one session per connection, attached again when it exists),
# otherwise the login shell.
TMUX_COMMAND = ('if command -v tmux >/dev/null 2>&1; then exec tmux new-session -A -s {name}; '
                'else exec "${{SHELL:-/bin/sh}}" -l; fi')


async def _tcp(host: str, port: int):
    """
    A connected TCP socket to the machine (IPv4 or IPv6, the first that answers), for AsyncSSH: only to an
    address in the networks the terminal may reach, resolved now and connected to as checked (netpolicy.py).
    """
    loop = asyncio.get_running_loop()
    try:
        addresses = await loop.run_in_executor(None, netpolicy.resolve, host, port)
    except netpolicy.NotAllowed as exc:
        raise SessionError(str(exc))
    last = None
    for family, kind, proto, address in addresses:
        sock = socket.socket(family, kind, proto)
        sock.setblocking(False)
        try:
            await loop.sock_connect(sock, address)
            return sock
        except OSError as exc:
            sock.close()
            last = exc
    raise last or OSError(f'{host} has no address')


class SessionError(Exception):
    """What the member is told when a session cannot be opened."""


class Session:
    def __init__(self, owner: str, connection: dict, cols: int, rows: int):
        self.id = uuid.uuid4().hex
        self.owner = owner
        self.connection = connection
        self.label = connection['label']
        self.target = f"{connection['username']}@{connection['hostname']}" + \
            (f":{connection['port']}" if int(connection['port']) != 22 else '')
        self.started = time.time()
        self.detached_at: Optional[float] = time.time()
        self.state = 'connecting'       # connecting, login, open, closed
        self.reason = ''
        self.cols, self.rows = cols, rows
        self.buffer = bytearray()
        # The transcript for the notebook (notebook.py): how much output there has been, how much of it is
        # recorded already, and the pages written.
        self.total = 0
        self.recorded_at = 0
        self.recorded: List[dict] = []
        self.record_day = time.strftime('%Y-%m-%d', time.localtime(self.started))
        self.was_open = False
        self.login_failed = False       # refused by the machine: counts towards the member's pause
        self.where = ''                 # the address of the browser it was last opened from
        self.ended = None               # when it ended
        self.on_end = None              # called with the session when it has ended (Sessions sets it)
        self.socket = None              # the attached browser's websocket, if any
        self.keys: 'asyncio.Queue[str]' = asyncio.Queue()
        self.conn: Optional[asyncssh.SSHClientConnection] = None
        self.process = None
        self.task: Optional[asyncio.Task] = None
        # The tmux session on the machine: "trellis", or "trellis-2" and on while another session of this
        # suite is open as the same user on the same machine (Sessions.open), so each has a screen of its own.
        self.tmux_name = 'trellis'

    # --- what the browser sees ---

    def info(self) -> dict:
        return {'id': self.id, 'connection': self.connection['id'], 'label': self.label, 'target': self.target,
                'state': self.state, 'reason': self.reason, 'attached': self.socket is not None,
                'started': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(self.started)),
                'day': time.strftime('%Y-%m-%d', time.localtime(self.started)),
                'record': bool(self.connection.get('record')), 'recorded': self.recorded,
                'tmux': self.tmux_name if self.connection.get('tmux') else None}

    async def output(self, data: bytes) -> None:
        self.total += len(data)
        self.buffer += data
        if len(self.buffer) > SCROLLBACK:
            del self.buffer[:len(self.buffer) - SCROLLBACK]
        if self.socket is not None:
            try:
                await self.socket.send_bytes(data)
            except Exception:
                self.socket = None
                self.detached_at = time.time()

    async def say(self, text: str) -> None:
        await self.output(text.replace('\n', '\r\n').encode())

    async def status(self) -> None:
        if self.socket is not None:
            try:
                await self.socket.send_str(json.dumps({'t': 'status', **self.info()}))
            except Exception:
                pass

    async def attach(self, socket, where: str = '') -> None:
        old, self.socket = self.socket, socket
        self.detached_at = None
        self.where = where or self.where
        print(f'[terminal] {self.owner} opened their session on {self.target} from {where or "an unknown address"}'
              f'{" (taking it over from another browser)" if old is not None else ""}', flush=True)
        if old is not None:
            try:
                # The browser let go of is told where it went, so a session taken unexpectedly is noticed.
                await old.send_str(json.dumps({'t': 'taken', 'session': self.id, 'where': where}))
                await old.close()
            except Exception:
                pass
        await socket.send_str(json.dumps({'t': 'status', **self.info()}))
        if self.buffer:
            await socket.send_bytes(bytes(self.buffer))

    def unrecorded(self):
        """The output since the last page written, and whether its start is gone (more than the buffer since)."""
        first = self.total - len(self.buffer)        # where the buffer starts in all the output there has been
        start = max(self.recorded_at, first)
        return bytes(self.buffer[start - first:]), self.recorded_at < first

    def mark_recorded(self, page: Optional[dict] = None) -> None:
        """After a page is written (or there was nothing to write). A failed one leaves the output to save by hand."""
        if page is None or 'note' in page:
            self.recorded_at = self.total
        if page is not None:
            self.recorded.append(page)

    def detach(self, socket) -> None:
        if self.socket is socket:
            self.socket = None
            self.detached_at = time.time()

    # --- what the browser sends ---

    async def typed(self, text: str) -> None:
        if self.state == 'open' and self.process is not None:
            self.process.stdin.write(text.encode())
        elif self.state == 'login':
            for ch in text:
                self.keys.put_nowait(ch)

    def answer(self, text: str) -> None:
        """A whole answer to the login's question, from the page's own box: sent exactly as typed there, so the
        browser's keyboard handling (dead keys, accents, a password manager) is what counts, not the terminal's."""
        if self.state == 'login':
            self.keys.put_nowait(('answer', text))

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = max(10, min(cols, 1000)), max(2, min(rows, 500))
        if self.process is not None:
            try:
                self.process.change_terminal_size(self.cols, self.rows)
            except Exception:
                pass

    async def ask(self, prompt: str, echo: bool) -> str:
        """A line typed in the terminal, shown or not as the machine asks, for the login only."""
        # The question in the log (never the answer), so a failed login shows what the machine asked.
        print(f'[terminal] {self.owner} on {self.target}: the machine asks {prompt.strip()!r}', flush=True)
        self.state = 'login'
        await self.status()
        while not self.keys.empty():
            self.keys.get_nowait()
        await self.say(prompt)
        if self.socket is not None:
            try:
                await self.socket.send_str(json.dumps({'t': 'ask', 'prompt': prompt.strip(), 'echo': bool(echo)}))
            except Exception:
                pass
        line = ''
        while True:
            try:
                ch = await asyncio.wait_for(self.keys.get(), timeout=ASK_TIMEOUT)
            except asyncio.TimeoutError:
                raise SessionError('Nothing was typed for five minutes: try again.')
            if isinstance(ch, tuple):          # the page's box: the whole answer at once
                await self.say(('' if not echo else ch[1]) + '\n')
                return ch[1]
            if ch in ('\r', '\n'):
                await self.say('\n')
                return line
            if ch in ('\x7f', '\b'):
                if line:
                    line = line[:-1]
                    if echo:
                        await self.output(b'\b \b')
                continue
            if ch == '\x03':                   # Ctrl-C: give up the login
                raise SessionError('Login cancelled.')
            if ch == '\x15':                   # Ctrl-U: start the line again
                if echo:
                    await self.output(b'\b \b' * len(line))
                line = ''
                continue
            if ch.isprintable():
                line += ch
                if echo:
                    await self.output(ch.encode())

    # --- the connection ---

    async def run(self) -> None:
        c = self.connection
        try:
            await self.say(f'Connecting to {self.target} ...\n')
            try:
                key = asyncssh.import_public_key(c['host_key'])
            except Exception:
                raise SessionError('The machine’s host key is not readable: ask an administrator to look at it again.')
            session = self
            # A question asked again means the last answer was wrong. A login of several steps (a
            # password, then a one-time code) asks different questions, which are not counted.
            asked: set = set()
            wrong = [0]
            # Keyboard-interactive tried, and whether the server then asked anything. OpenSSH without PAM lists
            # the method but fails it at once, asking nothing: tried again and again, that used up the server's
            # MaxAuthTries ("Too many authentication failures") before the password was ever asked.
            kbd = {'tries': 0, 'asked': False}

            def again(question) -> bool:
                """Whether to answer this question: False once MAX_TRIES answers were wrong."""
                if wrong[0] >= MAX_TRIES:
                    return False
                if question in asked:
                    wrong[0] += 1
                    if wrong[0] >= MAX_TRIES:
                        return False
                    asyncio.ensure_future(session.say('Permission denied, please try again.\n'))
                asked.add(question)
                return True

            class Client(asyncssh.SSHClient):
                def auth_banner_received(self, msg, lang):
                    asyncio.ensure_future(session.say(msg))

                def kbdint_auth_requested(self):
                    if wrong[0] >= MAX_TRIES or (kbd['tries'] and not kbd['asked']):
                        print(f'[terminal] {session.owner} on {session.target}: keyboard-interactive given up', flush=True)
                        return None          # on to the password
                    print(f'[terminal] {session.owner} on {session.target}: trying keyboard-interactive', flush=True)
                    kbd['tries'] += 1
                    kbd['asked'] = False
                    return ''

                async def kbdint_challenge_received(self, name, instructions, lang, prompts):
                    kbd['asked'] = True
                    if not prompts:
                        return []
                    if not again(tuple(p for p, _ in prompts)):
                        return None
                    if instructions:
                        await session.say(instructions + '\n')
                    return [await session.ask(prompt, echo) for prompt, echo in prompts]

                async def password_auth_requested(self):
                    print(f'[terminal] {session.owner} on {session.target}: trying password', flush=True)
                    if not again('password'):
                        return None
                    return await session.ask(f"{c['username']}@{c['hostname']}'s password: ", False)

            try:
                # The network connection within CONNECT_TIMEOUT, made here: AsyncSSH's own connect_timeout also
                # counts the login, which cut people off while they typed their password. The login has
                # LOGIN_TIMEOUT, from when the machine first answers.
                sock = await asyncio.wait_for(_tcp(c['hostname'], int(c['port'])), timeout=CONNECT_TIMEOUT)
                self.conn, _ = await asyncssh.create_connection(
                    Client, c['hostname'], int(c['port']), sock=sock, username=c['username'],
                    known_hosts=([key], [], []), client_keys=[], agent_path=None, password=None,
                    preferred_auth='keyboard-interactive,password', login_timeout=LOGIN_TIMEOUT,
                    keepalive_interval=60, config=[])
            except asyncssh.HostKeyNotVerifiable:
                raise SessionError('The machine answered with a different host key from the one it was added with. '
                                   'This can mean it was reinstalled, or that something is in between: nothing was '
                                   'sent. Ask an administrator to check it (HPC Terminal, Machines).')
            except asyncssh.PermissionDenied:
                self.login_failed = True
                raise SessionError('Login refused.' + (
                    ' Many machines refuse a password login as root whatever the password (OpenSSH\'s default, '
                    'PermitRootLogin prohibit-password): log in as your own user, and use sudo.'
                    if c['username'] == 'root' else ''))
            except (asyncssh.ConnectionLost, ConnectionResetError, asyncio.TimeoutError) as exc:
                # OpenSSH 9.8 and later turn an address away for a while after failed logins (PerSourcePenalties):
                # what that looks like from here is a connection dropped, or no answer.
                what = 'did not answer' if isinstance(exc, asyncio.TimeoutError) else 'dropped the connection'
                raise SessionError(f'{c["hostname"]}:{c["port"]} {what} before the login. If logins just failed, the '
                                   'machine may be turning this server away for a while (OpenSSH does after failed '
                                   'logins): wait a few minutes and try again. Otherwise it may be off, or not '
                                   'reachable from the suite\'s server.')
            except OSError as exc:
                raise SessionError(f'Could not reach {c["hostname"]}:{c["port"]}: {exc.strerror or exc}')
            except asyncssh.Error as exc:
                raise SessionError(f'The machine closed the connection: {exc.reason}')
            command = TMUX_COMMAND.format(name=self.tmux_name) if c.get('tmux') else None
            self.process = await self.conn.create_process(command, term_type='xterm-256color',
                                                          term_size=(self.cols, self.rows), encoding=None)
            self.state = 'open'
            self.was_open = True
            await self.status()

            async def pump(stream):
                while True:
                    data = await stream.read(65536)
                    if not data:
                        return
                    await self.output(data)

            await asyncio.gather(pump(self.process.stdout), pump(self.process.stderr))
            await self.process.wait_closed()
            self.reason = 'The session ended on the machine.'
        except SessionError as exc:
            self.reason = str(exc)
        except asyncio.CancelledError:
            self.reason = self.reason or 'Closed.'
        except Exception as exc:     # never the service's end: the member is told
            self.reason = f'The connection failed: {exc}'
        finally:
            if self.conn is not None:
                self.conn.close()
            # In the service's log (docker logs), for whoever looks after it: who, where, and why it ended.
            print(f'[terminal] session of {self.owner} on {self.target} ended '
                  f'({"after login" if self.was_open else "before login"}): {self.reason}', flush=True)
            self.state = 'closed'
            self.ended = time.time()
            self.detached_at = self.detached_at or time.time()
            try:
                await self.say(f'\n[{self.reason}]\n')
            except Exception:
                pass
            if self.on_end is not None:
                try:
                    page = await self.on_end(self)
                    if page and 'note' in page:
                        await self.say(f"[Recorded in your Lab Notebook, under {page['day']}.]\n")
                    elif page:
                        await self.say(f"[Could not record it in your Lab Notebook ({page['error']}): "
                                       f"use Save the session's text.]\n")
                except Exception:
                    pass
            await self.status()

    async def close(self, reason: str = 'Closed from the browser.') -> None:
        # Ended already: why it ended stands. Ending it again from a page still open on it had written
        # "Closed from the browser." over "Login refused." or "The session ended on the machine.".
        if self.state == 'closed' or (self.task is not None and self.task.done()):
            return
        self.reason = reason
        if self.task is not None and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass

    # --- files on the machine, for saving a script to the notebook ---

    async def sftp(self):
        if self.state != 'open' or self.conn is None:
            raise SessionError('The session is not open.')
        return await self.conn.start_sftp_client()


class Sessions:
    """Every open session, by id; each member sees only their own."""

    def __init__(self, keep_hours: float = 0, per_member: int = 6, total: int = 100):
        self.all: Dict[str, Session] = {}
        # 0: a session runs until its member ends it or it ends on the machine, however long nobody
        # looks at it; leaving work running to come back to from elsewhere is the point.
        self.keep = keep_hours * 3600
        self.on_end = None              # given each new session: what to do when it ends (record it)
        self.daily = None               # called with a session and the day to record (notebook.record)
        self.per_member = per_member
        self.total = total

    def overview(self, owners=None) -> List[dict]:
        """Who is connected where, for an administrator (owners None: everyone) or a lab lead (their members).
        Never what is on the screen."""
        out = []
        for s in sorted(self.all.values(), key=lambda s: s.started, reverse=True):
            if s.state == 'closed' or (owners is not None and s.owner not in owners):
                continue
            out.append({'id': s.id, 'owner': s.owner, 'label': s.label, 'target': s.target, 'state': s.state,
                        'started': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(s.started)),
                        'attached': s.socket is not None, 'where': s.where,
                        'away_since': None if s.detached_at is None else
                        time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(s.detached_at))})
        return out

    def mine(self, owner: str) -> List[Session]:
        return [s for s in self.all.values() if s.owner == owner]

    def get(self, session_id: str, owner: str) -> Optional[Session]:
        s = self.all.get(session_id)
        return s if s is not None and s.owner == owner else None

    def live_for(self, owner: str, connection_id: str) -> Optional[Session]:
        """The member's session on a connection still going, the newest: a link opens it again."""
        live = [s for s in self.mine(owner) if s.connection['id'] == connection_id and s.state != 'closed']
        return max(live, key=lambda s: s.started) if live else None

    def open(self, owner: str, connection: dict, cols: int, rows: int) -> Session:
        # A brake on guessing passwords through the terminal: many sessions at once could otherwise each have
        # their three tries. (The machines' own OpenSSH has its limits too.)
        now = time.time()
        failed = sorted(s.ended for s in self.mine(owner) if s.login_failed and s.ended and now - s.ended < FAILED_WINDOW)
        if len(failed) >= FAILED_LOGINS:
            wait = int(FAILED_WINDOW - (now - failed[-FAILED_LOGINS])) // 60 + 1
            print(f'[terminal] {owner}: paused after {len(failed)} failed logins', flush=True)
            raise SessionError(f'{len(failed)} logins were refused in the last {FAILED_WINDOW // 60} minutes: '
                               f'wait {wait} minute{"s" if wait != 1 else ""}, and check the user name and password.')
        if len([s for s in self.mine(owner) if s.state != 'closed']) >= self.per_member:
            raise SessionError(f'You have {self.per_member} sessions open: close one first.')
        if len([s for s in self.all.values() if s.state != 'closed']) >= self.total:
            raise SessionError('The terminal is at its limit of open sessions: try again later.')
        s = Session(owner, connection, cols, rows)
        # Every session ran tmux as "trellis": a second open as the same user on the same machine (a second
        # saved connection, say) attached to the first one's tmux, and the two pages showed one screen and
        # fought over its size. Each open one now has its own; the first is still "trellis", so work left
        # running in it is found again after a restart.
        taken = {x.tmux_name for x in self.all.values() if x.state != 'closed' and x.target == s.target}
        n = 1
        while s.tmux_name in taken:
            n += 1
            s.tmux_name = f'trellis-{n}'
        s.on_end = self.on_end
        self.all[s.id] = s
        print(f'[terminal] {owner} started a session on {s.target}', flush=True)
        s.task = asyncio.ensure_future(s.run())
        return s

    async def tidy(self, now: Optional[float] = None) -> None:
        """Forget closed sessions after an hour; with ``keep`` set, also close those nobody has looked at that long."""
        now = now or time.time()
        for s in list(self.all.values()):
            if s.socket is not None or s.detached_at is None:
                continue
            idle = now - s.detached_at
            if s.state != 'closed' and self.keep > 0 and idle > self.keep:
                await s.close(f'Closed after {self.keep / 3600:g} hours with no browser attached.')
            elif s.state == 'closed' and idle > 3600:
                self.all.pop(s.id, None)

    async def record_days(self, today: Optional[str] = None) -> None:
        """Past midnight: each session still running that records to the notebook gets the day just past."""
        today = today or time.strftime('%Y-%m-%d')
        for s in list(self.all.values()):
            if s.state == 'open' and s.record_day != today and s.connection.get('record') and self.daily is not None:
                day, s.record_day = s.record_day, today
                try:
                    await self.daily(s, day)
                except Exception:
                    pass

    async def close_all(self) -> None:
        for s in list(self.all.values()):
            await s.close('The terminal service stopped.')

