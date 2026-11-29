"""The HPC Terminal, against a real SSH server started here (AsyncSSH), through the web service."""
import asyncio
import json
import sqlite3
import time

import asyncssh
import pytest
from aiohttp.test_utils import TestClient, TestServer

import app as terminal_app
import netpolicy
import notebook as notebook_module
import sessions as sessions_module
from aiohttp import web

PASSWORD = 'secret'


class Server(asyncssh.SSHServer):
    def begin_auth(self, username):
        return True

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        return password == PASSWORD


class TwoStepServer(Server):
    """A login of two questions, as with a one-time code: the password, then the code."""

    def password_auth_supported(self):
        return False

    def kbdint_auth_supported(self):
        return True

    def get_kbdint_challenge(self, username, lang, submethods):
        self.step = 1
        return '', 'Two-step login', '', [('Password: ', False)]

    def validate_kbdint_response(self, username, responses):
        if self.step == 1:
            if responses != [PASSWORD]:
                return False
            self.step = 2
            return '', '', '', [('Verification code: ', True)]
        return responses == ['123456']


class NoPamServer(Server):
    """As OpenSSH without PAM: keyboard-interactive listed, but failed at once without a question."""

    def kbdint_auth_supported(self):
        return True

    def get_kbdint_challenge(self, username, lang, submethods):
        return False


async def shell(process):
    process.stdout.write('Welcome to the test HPC\r\n$ ')
    while True:
        try:
            data = await process.stdin.read(1024)
        except asyncssh.TerminalSizeChanged:
            continue                       # a resize, taken as a real shell takes it
        except asyncssh.BreakReceived:
            break
        if not data or 'exit' in data:
            break
        process.stdout.write(data.upper())
    process.exit(0)


class World:
    """An SSH server, the account directory (ada is an administrator, bob and cy are not) and the service."""

    def __init__(self, tmp_path, server=Server, idle=None, notebook_up=True):
        self.tmp = tmp_path
        self.server = server
        self.idle = idle
        self.notebook_up = notebook_up
        self.pages = []                    # what the stand-in notebook was given, page by page

    async def __aenter__(self):
        users = self.tmp / 'moclo.db'
        conn = sqlite3.connect(users)
        conn.execute('CREATE TABLE users (username TEXT, is_admin INTEGER)')
        conn.executemany('INSERT INTO users VALUES (?, ?)', [('ada', 1), ('bob', 0), ('cy', 0)])
        conn.commit()
        conn.close()
        self.mp = pytest.MonkeyPatch()
        self.mp.setenv('MOCLO_DB', str(users))
        # The suite's labs: lee leads the lab bob is in; cy is in another.
        suite = self.tmp / 'suite.db'
        conn = sqlite3.connect(suite)
        conn.execute("CREATE TABLE lab_members (username TEXT, lab_id TEXT, role TEXT DEFAULT 'member', lab_admin INTEGER DEFAULT 0)")
        conn.executemany('INSERT INTO lab_members VALUES (?, ?, ?, ?)',
                         [('lee', 'lab1', 'lab_lead', 0), ('bob', 'lab1', 'member', 0), ('cy', 'lab2', 'member', 0)])
        conn.commit()
        conn.close()
        self.mp.setenv('SUITE_DATABASE_PATH', str(suite))
        # The test machine is on this computer: its network is the one allowed here.
        self.mp.setenv('ALLOWED_NETWORKS', '127.0.0.0/8')
        files = self.tmp / 'home'
        (files / 'jobs').mkdir(parents=True)
        (files / 'jobs' / 'align.sh').write_text('#!/bin/sh\n#SBATCH --mem=64G\nbwa mem ref.fa reads.fq > out.sam\n')
        (files / 'big.bin').write_bytes(b'\0' * 100)
        self.key = asyncssh.generate_private_key('ssh-ed25519')
        self.ssh = await asyncssh.create_server(
            self.server, '127.0.0.1', 0, server_host_keys=[self.key], process_factory=shell,
            sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(files).encode()))
        self.port = self.ssh.sockets[0].getsockname()[1]
        self.notebook = TestClient(TestServer(self._notebook()))
        await self.notebook.start_server()
        self.mp.setenv('NOTEBOOK_INTERNAL', str(self.notebook.make_url('/notebook')).rstrip('/'))
        self.app = terminal_app.create_app(self.tmp / 'data', prefix='/terminal', keep_hours=1, idle_seconds=self.idle)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        return self

    def _notebook(self):
        """The Lab Notebook's API, as much of it as a transcript page needs, keeping what it is given."""
        pages = self.pages
        up = self.notebook_up

        async def days(request):
            if not up:
                return web.json_response({'error': 'down for maintenance'}, status=503)
            body = await request.json()
            return web.json_response({'note': {'id': 'day-' + body['date']}}, status=201)

        async def notes(request):
            body = await request.json()
            pages.append({'member': request.headers.get('X-Suite-User'), 'day': body['parent_id'][4:],
                          'title': body['title']})
            return web.json_response({'note': {'id': f'page{len(pages)}', 'version': 1}}, status=201)

        async def attachments(request):
            form = await request.post()
            pages[-1]['file'] = form['file'].file.read().decode()
            return web.json_response({'attachments': [{'id': 'a1', 'name': form['file'].filename}]}, status=201)

        async def put(request):
            pages[-1]['html'] = (await request.json())['content'][0]['html']
            return web.json_response({'note': {}})

        nb = web.Application()
        nb.router.add_post('/notebook/api/days', days)
        nb.router.add_post('/notebook/api/notes', notes)
        nb.router.add_post('/notebook/api/notes/{id}/attachments', attachments)
        nb.router.add_put('/notebook/api/notes/{id}', put)
        return nb

    async def __aexit__(self, *exc):
        await self.notebook.close()
        await self.client.close()
        self.ssh.close()
        self.mp.undo()

    def call(self, method, path, user='bob', body=None, headers=None):
        h = {'X-Suite-User': user, **(headers or {})}
        return self.client.request(method, path, json=body, headers=h)

    async def machine(self):
        res = await self.call('POST', '/api/hosts', 'ada', {'name': 'Test HPC', 'hostname': '127.0.0.1', 'port': self.port})
        assert res.status == 201, await res.text()
        return await res.json()

    async def connection(self, user='bob', host=None, tmux=False, record=True):
        host = host or await self.machine()
        res = await self.call('POST', '/api/connections', user, {'host_id': host['id'], 'username': user, 'tmux': tmux,
                                                                 'record': record})
        assert res.status == 201, await res.text()
        return await res.json()

    async def socket(self, user='bob', **query):
        return await self.client.ws_connect('/api/ws', params=query, headers={'X-Suite-User': user})


async def read_until(ws, text, timeout=10):
    """Terminal output until ``text`` appears; status messages along the way are kept too."""
    out, statuses = b'', []
    end = time.time() + timeout
    while text.encode() not in out:
        msg = await asyncio.wait_for(ws.receive(), timeout=max(0.1, end - time.time()))
        if msg.type.name == 'BINARY':
            out += msg.data
        elif msg.type.name == 'TEXT':
            statuses.append(json.loads(msg.data))
        else:
            raise AssertionError(f'closed before {text!r}: {out!r}')
    return out.decode(errors='replace'), statuses


async def send(ws, text):
    await ws.send_str(json.dumps({'t': 'in', 'd': text}))


def run(coro):
    asyncio.run(coro)


# --- machines and connections -------------------------------------------------------------------------

def test_only_administrators_add_machines_and_the_host_key_is_read(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            res = await w.call('POST', '/api/hosts', 'bob', {'name': 'x', 'hostname': '127.0.0.1', 'port': w.port})
            assert res.status == 403
            host = await w.machine()
            assert host['fingerprint'] == w.key.get_fingerprint('sha256')
            assert (await w.call('POST', '/api/hosts', 'ada', {'name': 'x', 'hostname': '127.0.0.1',
                                                               'port': w.port})).status == 409
            assert (await w.call('POST', '/api/hosts', 'ada', {'name': 'x', 'hostname': 'bad host;rm',
                                                               'port': 22})).status == 400
            listed = await (await w.call('GET', '/api/hosts')).json()
            assert [h['name'] for h in listed] == ['Test HPC'] and 'host_key' not in listed[0]
            assert (await w.call('GET', '/api/hosts', '')).status == 401
    run(go())


def test_each_member_has_their_own_connections(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            assert c['link'] == f"/terminal/c/{c['id']}" and c['label'] == 'bob@Test HPC'
            assert await (await w.call('GET', '/api/connections', 'cy')).json() == []
            assert (await w.call('DELETE', f"/api/connections/{c['id']}", 'cy')).status == 404
            bad = await w.call('POST', '/api/connections', 'bob', {'host_id': 'nope', 'username': 'bob'})
            assert bad.status == 400                                 # only the lab's machines
            bad = await w.call('POST', '/api/connections', 'bob', {'host_id': c['host_id'], 'username': 'bob; ls'})
            assert bad.status == 400
            res = await w.call('PATCH', f"/api/connections/{c['id']}", 'bob', {'label': 'Cluster', 'tmux': True})
            assert (await res.json())['label'] == 'Cluster'
    run(go())


def test_changes_from_another_site_are_refused(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            host = await w.machine()
            res = await w.call('POST', '/api/connections', 'bob', {'host_id': host['id'], 'username': 'bob'},
                               headers={'Origin': 'https://evil.example'})
            assert res.status == 403
            # The proxy passes the host without its port; the browser's Origin has it.
            res = await w.call('POST', '/api/connections', 'bob', {'host_id': host['id'], 'username': 'bob'},
                               headers={'Origin': 'https://127.0.0.1:8080', 'Host': '127.0.0.1'})
            assert res.status == 201
            with pytest.raises(Exception):
                await w.client.ws_connect('/api/ws', params={'connection': 'x'},
                                          headers={'X-Suite-User': 'bob', 'Origin': 'https://evil.example'})
    run(go())


# --- the terminal --------------------------------------------------------------------------------------

def test_log_in_type_leave_and_come_back(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'], cols=80, rows=24)
            out, statuses = await read_until(ws, 'assword:')
            assert 'Connecting to bob@127.0.0.1' in out and any(s.get('state') == 'login' for s in statuses)
            await send(ws, PASSWORD + '\r')
            out, statuses = await read_until(ws, 'Welcome to the test HPC')
            assert PASSWORD not in out                               # never echoed
            await send(ws, 'hello\r')
            await read_until(ws, 'HELLO')
            session = statuses[-1]['id'] if statuses else None
            await ws.close()
            await asyncio.sleep(0.2)

            listed = await (await w.call('GET', '/api/sessions')).json()
            assert listed[0]['state'] == 'open' and not listed[0]['attached']
            session = listed[0]['id']
            # Back by the connection's link: the same session, its output so far sent again.
            ws = await w.socket(connection=c['id'])
            out, statuses = await read_until(ws, 'HELLO')
            assert 'Welcome to the test HPC' in out and statuses[0]['id'] == session
            # Someone else cannot attach to it, nor see it.
            other = await w.socket('cy', session=session)
            msg = json.loads((await other.receive()).data)
            assert msg['t'] == 'error'
            assert await (await w.call('GET', '/api/sessions', 'cy')).json() == []
            assert (await w.call('POST', f'/api/sessions/{session}/close', 'cy', {})).status == 404

            # A script read from the machine, for the notebook.
            res = await w.call('GET', f'/api/sessions/{session}/files?path=jobs')
            files = await res.json()
            assert res.status == 200, files
            assert [e['name'] for e in files['entries']] == ['align.sh']
            f = await (await w.call('GET', f'/api/sessions/{session}/file?path=jobs/align.sh')).json()
            assert f['name'] == 'align.sh' and '#SBATCH --mem=64G' in f['text'] and len(f['modified_day']) == 10
            assert (await w.call('GET', f'/api/sessions/{session}/file?path=big.bin')).status == 400
            assert (await w.call('GET', f'/api/sessions/{session}/file?path=jobs/align.sh', 'cy')).status == 404

            # A second session on the same connection, asked for.
            ws2 = await w.socket(connection=c['id'], new='1')
            await read_until(ws2, 'assword:')
            await ws2.close()
            assert len(await (await w.call('GET', '/api/sessions')).json()) == 2

            res = await w.call('POST', f'/api/sessions/{session}/close', 'bob', {})
            assert (await res.json())['state'] == 'closed'
            await ws.close()
    run(go())


def test_a_wrong_password_is_refused(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            for _ in range(sessions_module.MAX_TRIES):
                await read_until(ws, 'assword:')
                await send(ws, 'wrong\r')
            out, _ = await read_until(ws, 'Login refused')
            assert out.count('assword:') <= 1          # asked no more than the limit
            listed = await (await w.call('GET', '/api/sessions')).json()
            assert listed[0]['state'] == 'closed'
    run(go())


def test_a_machine_with_another_host_key_is_not_logged_in_to(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            host = await w.machine()
            other = asyncssh.generate_private_key('ssh-ed25519')
            w.app['store'].set_host_key(host['id'], other.export_public_key('openssh').decode(),
                                        other.get_fingerprint('sha256'))
            c = await w.connection('bob', host)
            ws = await w.socket(connection=c['id'])
            out, _ = await read_until(ws, 'different host key')
            assert 'password' not in out
            # An administrator reads it again; accepted only with the fingerprint they were shown.
            now = await (await w.call('POST', f"/api/hosts/{host['id']}/rescan", 'ada', {})).json()
            assert now['changed'] and now['fingerprint'] == w.key.get_fingerprint('sha256')
            assert (await w.call('POST', f"/api/hosts/{host['id']}/rescan", 'bob', {})).status == 403
            done = await (await w.call('POST', f"/api/hosts/{host['id']}/rescan", 'ada',
                                       {'accept': now['fingerprint']})).json()
            assert done['fingerprint'] == now['fingerprint']
            ws = await w.socket(connection=c['id'], new='1')
            await read_until(ws, 'assword:')
            await ws.close()
    run(go())


def test_sessions_left_alone_are_closed_after_a_while(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            await read_until(ws, 'assword:')
            await send(ws, PASSWORD + '\r')
            await read_until(ws, 'Welcome')
            await ws.close()
            await asyncio.sleep(0.2)
            sessions = w.app['sessions']
            await sessions.tidy(now=time.time() + 30)            # within the hour kept: still open
            assert [s.state for s in sessions.mine('bob')] == ['open']
            await sessions.tidy(now=time.time() + 2 * 3600)
            assert [s.state for s in sessions.mine('bob')] == ['closed']
            assert 'no browser attached' in sessions.mine('bob')[0].reason
    run(go())


def test_the_limit_of_sessions_per_member(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            w.app['sessions'].per_member = 2
            for _ in range(2):
                ws = await w.socket(connection=c['id'], new='1')
                await read_until(ws, 'assword:')
            ws = await w.socket(connection=c['id'], new='1')
            msg = json.loads((await ws.receive()).data)
            assert msg['t'] == 'error' and 'sessions open' in msg['message']
    run(go())


def test_pages_and_health(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            health = await (await w.call('GET', '/health', '')).json()
            assert health['status'] == 'healthy' and health['version'] == terminal_app.APP_VERSION
            home = await (await w.call('GET', '/', 'ada')).text()
            assert 'id="machines-card"' in home and 'data-notebook="/notebook"' in home
            assert 'id="machines-card"' not in await (await w.call('GET', '/', 'bob')).text()
            page = await (await w.call('GET', '/c/anything', 'bob')).text()
            assert 'xterm.js' in page and 'id="terminal"' in page
            assert 'data-idle="300"' in page and 'data-login="/account/login"' in page   # 5 minutes, by default
            assert (await w.call('GET', '/', '')).status == 401
            assert 'tmux' in await (await w.call('GET', '/help', 'bob')).text()
    run(go())


def test_a_login_with_a_one_time_code(tmp_path):
    async def go():
        async with World(tmp_path, TwoStepServer) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            out, _ = await read_until(ws, 'Password: ')
            assert 'Two-step login' in out
            await send(ws, PASSWORD + '\r')
            await read_until(ws, 'Verification code: ')
            await send(ws, '123456\r')
            out, statuses = await read_until(ws, 'Welcome to the test HPC')
            assert '123456' in out and PASSWORD not in out          # the code is shown as typed, the password not
            assert 'Permission denied' not in out                  # two questions, not two tries
    run(go())


def test_a_terminal_left_alone_is_locked_and_the_session_carries_on(tmp_path):
    async def go():
        async with World(tmp_path, idle=1.0) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            await read_until(ws, 'assword:')
            await send(ws, PASSWORD + '\r')
            await read_until(ws, 'Welcome')
            # Kept open while something happens: typing, or the page saying the mouse moved.
            for _ in range(4):
                await asyncio.sleep(0.4)
                await ws.send_str(json.dumps({'t': 'active'}))
            assert not ws.closed
            # Then nothing: locked and let go of.
            locked = None
            end = time.time() + 5
            while locked is None and time.time() < end:
                msg = await asyncio.wait_for(ws.receive(), timeout=5)
                if msg.type.name == 'TEXT' and json.loads(msg.data).get('t') == 'locked':
                    locked = json.loads(msg.data)
            assert locked is not None
            msg = await asyncio.wait_for(ws.receive(), timeout=5)
            assert msg.type.name in ('CLOSE', 'CLOSING', 'CLOSED')
            listed = await (await w.call('GET', '/api/sessions')).json()
            assert listed[0]['state'] == 'open' and not listed[0]['attached']      # still running, waiting
    run(go())


def test_a_session_left_alone_runs_on_by_default(tmp_path):
    async def go():
        sessions = sessions_module.Sessions()                 # the service's default: never closed for being left
        s = sessions_module.Session('bob', {'id': 'c', 'label': 'x', 'username': 'bob', 'hostname': 'h', 'port': 22}, 80, 24)
        s.state, s.detached_at = 'open', time.time() - 30 * 24 * 3600   # a month with no browser
        sessions.all[s.id] = s
        await sessions.tidy()
        assert s.state == 'open' and s.id in sessions.all
    run(go())


def test_what_was_printed_while_away_is_shown_on_return(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            await read_until(ws, 'assword:')
            await send(ws, PASSWORD + '\r')
            await read_until(ws, 'Welcome')
            await ws.close()
            await asyncio.sleep(0.2)
            # Output arrives with no browser attached, as from a job left running.
            [session] = w.app['sessions'].mine('bob')
            for i in range(200):
                await session.output(f'step {i} done\r\n'.encode())
            # Back, from "another computer": all of it, before anything new.
            ws = await w.socket(connection=c['id'])
            out, _ = await read_until(ws, 'step 199 done')
            assert 'Welcome to the test HPC' in out and 'step 0 done' in out
            await ws.close()
    run(go())



# --- the transcript, in the notebook ------------------------------------------------------------------

def test_plain_text_of_a_terminals_output():
    raw = (b'\x1b]0;bob@hpc: ~\x07\x1b[1;32mbob@hpc\x1b[0m:~$ ls\r\n'
           b'progress 10%\rprogress 55%\rprogress 100%\r\n'
           b'tpyo\b\b\bypo\r\n\r\n\r\n\r\ndone\r\n')
    assert notebook_module.plain_text(raw) == 'bob@hpc:~$ ls\nprogress 100%\ntypo\n\ndone'


async def _logged_in(w, record=True):
    c = await w.connection('bob', record=record)
    ws = await w.socket(connection=c['id'])
    await read_until(ws, 'assword:')
    await send(ws, PASSWORD + '\r')
    await read_until(ws, 'Welcome')
    return c, ws


def test_a_session_is_recorded_in_the_notebook_under_today_when_it_ends(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c, ws = await _logged_in(w)
            assert c['record'] is True
            await send(ws, 'align reads\r')
            await read_until(ws, 'ALIGN READS')
            await send(ws, 'exit\r')
            out, _ = await read_until(ws, 'Recorded in your Lab Notebook')
            [page] = w.pages
            assert page['member'] == 'bob' and page['day'] == time.strftime('%Y-%m-%d')
            assert page['title'].startswith('Terminal: bob@Test HPC, ' + time.strftime('%Y-%m-%d'))
            assert 'ALIGN READS' in page['file'] and PASSWORD not in page['file']
            assert 'ALIGN READS' in page['html'] and 'data-attachment="a1"' in page['html']
            listed = await (await w.call('GET', '/api/sessions')).json()
            assert listed[0]['recorded'] == [{'day': time.strftime('%Y-%m-%d'), 'note': 'page1'}]
    run(go())


def test_nothing_is_recorded_when_turned_off_or_when_the_login_failed(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c, ws = await _logged_in(w, record=False)
            await send(ws, 'exit\r')
            await read_until(ws, 'ended on the machine')
            c2 = await w.connection('bob', host={'id': c['host_id']})
            ws = await w.socket(connection=c2['id'])
            for _ in range(sessions_module.MAX_TRIES):
                await read_until(ws, 'assword:')
                await send(ws, 'wrong\r')
            await read_until(ws, 'Login refused')
            await asyncio.sleep(0.2)
            assert w.pages == []
    run(go())


def test_a_session_running_past_midnight_records_each_day(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c, ws = await _logged_in(w)
            await send(ws, 'monday work\r')
            await read_until(ws, 'MONDAY WORK')
            [session] = w.app['sessions'].mine('bob')
            first_day = session.record_day
            await w.app['sessions'].record_days(today='2099-01-01')      # midnight passes
            assert [p['day'] for p in w.pages] == [first_day]
            assert 'MONDAY WORK' in w.pages[0]['file'] and 'still running' in w.pages[0]['html']
            await send(ws, 'tuesday work\r')
            await read_until(ws, 'TUESDAY WORK')
            await send(ws, 'exit\r')
            await read_until(ws, 'Recorded in your Lab Notebook')
            second = w.pages[1]
            assert 'TUESDAY WORK' in second['file'] and 'MONDAY WORK' not in second['file']   # only what is new
            assert '(continued)' in second['title'] and 'Continued from the page of' in second['html']
    run(go())


def test_when_the_notebook_cannot_be_reached_the_text_is_kept_to_save_by_hand(tmp_path):
    async def go():
        async with World(tmp_path, notebook_up=False) as w:
            c, ws = await _logged_in(w)
            await send(ws, 'exit\r')
            out, _ = await read_until(ws, "use Save the session's text")
            assert 'down for maintenance' in out
            [session] = w.app['sessions'].mine('bob')
            data, _ = session.unrecorded()
            assert b'Welcome to the test HPC' in data                       # not taken as recorded
    run(go())


def test_a_server_that_lists_keyboard_interactive_but_asks_nothing_still_gets_the_password(tmp_path):
    async def go():
        async with World(tmp_path, NoPamServer) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            out, _ = await read_until(ws, "password: ")              # asked, not "Too many authentication failures"
            await send(ws, PASSWORD + '\r')
            await read_until(ws, 'Welcome to the test HPC')
    run(go())


def test_a_refused_root_login_says_why(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            host = await w.machine()
            res = await w.call('POST', '/api/connections', 'bob', {'host_id': host['id'], 'username': 'root'})
            c = await res.json()
            ws = await w.socket(connection=c['id'])
            for _ in range(sessions_module.MAX_TRIES):
                await read_until(ws, 'assword:')
                await send(ws, 'wrong\r')
            out, _ = await read_until(ws, 'PermitRootLogin')
            assert 'log in as your own user' in out
    run(go())


def test_a_machine_that_does_not_answer_is_said_so(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            host = await w.machine()
            c = await w.connection('bob', host)
            w.ssh.close()                                     # the machine goes away
            await asyncio.sleep(0.1)
            ws = await w.socket(connection=c['id'])
            out, _ = await read_until(ws, ']')
            assert 'Could not reach 127.0.0.1' in out or 'before the login' in out
            assert not out.rstrip().endswith(': ]')           # never an empty reason
    run(go())


def test_typing_the_password_slowly_is_not_cut_off(tmp_path, monkeypatch):
    # The connect limit is for the machine to answer; the login has its own, much longer one.
    monkeypatch.setattr(sessions_module, 'CONNECT_TIMEOUT', 0.5)
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            await read_until(ws, 'assword:')
            await asyncio.sleep(1.5)                          # three times the connect limit, thinking
            await send(ws, PASSWORD + '\r')
            await read_until(ws, 'Welcome to the test HPC')
    run(go())


def test_the_login_question_can_be_answered_from_the_pages_own_box(tmp_path):
    # Characters a terminal's key handling can mangle (dead keys, accents): the box sends them as they are.
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            ws = await w.socket(connection=c['id'])
            asked = None
            while asked is None:
                msg = await asyncio.wait_for(ws.receive(), timeout=10)
                if msg.type.name == 'TEXT' and json.loads(msg.data).get('t') == 'ask':
                    asked = json.loads(msg.data)
            assert asked['prompt'].endswith('assword:') and asked['echo'] is False
            await ws.send_str(json.dumps({'t': 'answer', 'd': PASSWORD}))
            out, _ = await read_until(ws, 'Welcome to the test HPC')
            assert PASSWORD not in out
    run(go())


def test_many_refused_logins_make_a_member_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions_module, 'FAILED_LOGINS', 2)
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            for _ in range(2):
                ws = await w.socket(connection=c['id'], new='1')
                for _ in range(sessions_module.MAX_TRIES):
                    await read_until(ws, 'assword:')
                    await send(ws, 'wrong' + chr(13))
                await read_until(ws, 'Login refused')
                await ws.close()
            ws = await w.socket(connection=c['id'], new='1')
            msg = json.loads((await ws.receive()).data)
            assert msg['t'] == 'error' and 'refused in the last 10 minutes' in msg['message']
            # Someone else is not held up by it.
            c2 = await w.connection('cy', host={'id': c['host_id']})
            ws2 = await w.socket('cy', connection=c2['id'])
            await read_until(ws2, 'assword:')
    run(go())


def test_a_browser_that_loses_its_session_is_told_where_it_went(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            c = await w.connection('bob')
            first = await w.socket(connection=c['id'])
            await read_until(first, 'assword:')
            second = await w.client.ws_connect('/api/ws', params={'connection': c['id']},
                                               headers={'X-Suite-User': 'bob', 'X-Real-IP': '10.1.2.3'})
            taken = None
            while taken is None:
                msg = await asyncio.wait_for(first.receive(), timeout=10)
                if msg.type.name == 'TEXT' and json.loads(msg.data).get('t') == 'taken':
                    taken = json.loads(msg.data)
            assert taken['where'] == '10.1.2.3'
            await second.close()
    run(go())



# --- the networks the terminal may reach --------------------------------------------------------------

def test_only_the_allowed_networks_are_permitted(monkeypatch):
    monkeypatch.setenv('ALLOWED_NETWORKS', '192.168.2.0/24')
    assert netpolicy.permitted('192.168.2.19') and not netpolicy.permitted('192.168.3.1')
    assert not netpolicy.permitted('131.211.32.87') and not netpolicy.permitted('127.0.0.1')
    monkeypatch.delenv('ALLOWED_NETWORKS')                      # unset: private networks only
    assert netpolicy.permitted('10.4.5.6') and netpolicy.permitted('192.168.2.19')
    assert not netpolicy.permitted('131.211.32.87') and not netpolicy.permitted('8.8.8.8')
    assert not netpolicy.permitted('127.0.0.1') and not netpolicy.permitted('169.254.169.254')   # never the server, nor cloud metadata
    with pytest.raises(netpolicy.NotAllowed, match='outside the networks'):
        netpolicy.resolve('127.0.0.1', 22)


def test_a_machine_outside_the_allowed_networks_is_not_added_nor_reached(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            host = await w.machine()                                       # 127.0.0.1: allowed here
            c = await w.connection('bob', host)
            w.mp.setenv('ALLOWED_NETWORKS', '192.168.2.0/24')            # then the limit is narrowed
            res = await w.call('POST', '/api/hosts', 'ada', {'name': 'x', 'hostname': '127.0.0.2', 'port': w.port})
            assert res.status == 400 and 'outside the networks' in (await res.json())['error']
            ws = await w.socket(connection=c['id'])
            out, _ = await read_until(ws, 'outside the networks')         # checked again on connecting
            assert 'assword' not in out
            me = await (await w.call('GET', '/api/me', 'ada')).json()
            assert me['networks'] == '192.168.2.0/24'
    run(go())


# --- the overview: administrators and lab leads -------------------------------------------------------

def test_administrators_and_lab_leads_see_open_sessions_and_members_do_not(tmp_path):
    async def go():
        async with World(tmp_path) as w:
            host = await w.machine()
            sockets = {}
            for user in ('bob', 'cy'):
                c = await w.connection(user, host)
                sockets[user] = await w.client.ws_connect('/api/ws', params={'connection': c['id']},
                                                          headers={'X-Suite-User': user, 'X-Real-IP': f'10.0.0.{len(user)}'})
                await read_until(sockets[user], 'assword:')
            everyone = await (await w.call('GET', '/api/overview', 'ada')).json()
            assert everyone['everyone'] is True and {s['owner'] for s in everyone['sessions']} == {'bob', 'cy'}
            assert all('buffer' not in s and 'text' not in s for s in everyone['sessions'])     # never the screen
            lab = await (await w.call('GET', '/api/overview', 'lee')).json()
            assert lab['everyone'] is False and [s['owner'] for s in lab['sessions']] == ['bob']
            assert lab['sessions'][0]['where'] == '10.0.0.3' and lab['sessions'][0]['attached'] is True
            assert (await w.call('GET', '/api/overview', 'cy')).status == 403
            assert (await w.call('GET', '/api/overview', 'bob')).status == 403
            # A lab lead ends their member's session, not someone else's.
            cys = next(s for s in everyone['sessions'] if s['owner'] == 'cy')
            assert (await w.call('POST', f"/api/overview/{cys['id']}/end", 'lee', {})).status == 404
            bobs = lab['sessions'][0]
            assert (await w.call('POST', f"/api/overview/{bobs['id']}/end", 'lee', {})).status == 200
            out, _ = await read_until(sockets['bob'], 'Ended by lee')
            assert [s['owner'] for s in (await (await w.call('GET', '/api/overview', 'ada')).json())['sessions']] == ['cy']
            home = await (await w.call('GET', '/', 'lee')).text()
            assert 'id="overview-card"' in home and 'id="overview-card"' not in await (await w.call('GET', '/', 'bob')).text()
    run(go())


def test_every_module_is_copied_into_the_image():
    """The Dockerfile lists the files it copies: a module left off it starts in the tests and not in the image."""
    from pathlib import Path
    here = Path(__file__).parent
    copied = next(line for line in (here / 'Dockerfile').read_text().splitlines() if line.startswith('COPY app.py'))
    modules = {p.name for p in here.glob('*.py') if not p.name.startswith('test_')}
    assert modules <= set(copied.split()), sorted(modules - set(copied.split()))



def test_the_networks_saved_on_the_dashboard_count_at_once_within_the_servers_limit(tmp_path, monkeypatch):
    suite = tmp_path / 'suite.db'
    conn = sqlite3.connect(suite)
    conn.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)')
    conn.commit()
    monkeypatch.setenv('SUITE_DATABASE_PATH', str(suite))
    monkeypatch.setenv('ALLOWED_NETWORKS', '192.168.2.0/24')
    assert netpolicy.source() == 'env' and netpolicy.permitted('192.168.2.19')

    def save(entries):
        c = sqlite3.connect(suite)
        c.execute("INSERT INTO settings VALUES ('terminal.networks', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (json.dumps(entries),))
        c.commit()
        c.close()
    save([{'network': '131.211.32.0/24', 'note': 'UU'}, {'network': '10.5.0.0/16', 'note': ''}])
    assert netpolicy.source() == 'dashboard'
    assert netpolicy.permitted('131.211.32.87') and netpolicy.permitted('10.5.1.2')
    assert not netpolicy.permitted('192.168.2.19')                      # the dashboard's list replaces .env's
    monkeypatch.setenv('NETWORK_LIMIT', '10.0.0.0/8')                    # the server's bound
    assert not netpolicy.permitted('131.211.32.87') and netpolicy.permitted('10.5.1.2')
    save('not a list of networks')
    assert netpolicy.allowed() == [] and not netpolicy.permitted('10.5.1.2')   # unreadable: nothing, not everything


def test_each_open_session_as_the_same_user_on_a_machine_has_its_own_tmux(monkeypatch):
    # All were "trellis": a second session as root@tower attached to the first one's tmux, one screen on two pages.
    async def nothing(self):
        return None
    monkeypatch.setattr(sessions_module.Session, 'run', nothing)

    async def go():
        sessions = sessions_module.Sessions()
        tower = {'id': 'c1', 'label': 'x', 'username': 'root', 'hostname': 'tower', 'port': 22, 'tmux': True}
        again = dict(tower, id='c2', label='y')                  # a second connection saved to the same place
        first = sessions.open('bob', tower, 80, 24)
        second = sessions.open('bob', again, 80, 24)
        third = sessions.open('bob', tower, 80, 24)
        assert [first.tmux_name, second.tmux_name, third.tmux_name] == ['trellis', 'trellis-2', 'trellis-3']
        assert first.info()['tmux'] == 'trellis'
        # Another user, or another machine, has a "trellis" of its own.
        assert sessions.open('bob', dict(tower, id='c3', username='bob'), 80, 24).tmux_name == 'trellis'
        assert sessions.open('bob', dict(tower, id='c4', hostname='other'), 80, 24).tmux_name == 'trellis'
        # Once the first has ended, its name is free: after a restart, the first opened finds the work left in it.
        first.state = 'closed'
        assert sessions.open('bob', tower, 80, 24).tmux_name == 'trellis'
        await asyncio.sleep(0)
    run(go())


def test_ending_a_session_that_has_ended_keeps_why_it_ended():
    async def go():
        s = sessions_module.Session('bob', {'id': 'c', 'label': 'x', 'username': 'bob', 'hostname': 'h', 'port': 22}, 80, 24)
        s.state, s.reason = 'closed', 'Login refused.'
        await s.close('Closed from the browser.')
        assert s.reason == 'Login refused.'
    run(go())


def test_a_sessions_page_keeps_its_connection_so_it_can_be_opened_again():
    from pathlib import Path
    import pages
    js = (Path(__file__).with_name('static') / 'terminal.js').read_text(encoding='utf-8')
    assert "'/s/' + s.id + '?c=' + encodeURIComponent(s.connection)" in js
    assert "new URLSearchParams(window.location.search).get('c')" in js
    assert "'Session not found'" in js                         # not "Connecting…" for ever
    page = pages.terminal('/terminal', '/notebook', 'bob')
    assert 'id="reopen"' in page
    assert '>bob</span>' in page and 'Log out' in page and 'Log out' in pages.home('/terminal', '/notebook', 'bob', False)
    # Every page names who is signed in beside Log out, Help and About too.
    for other in (pages.help_page('/terminal', 'bob'), pages.about_page('/terminal', '0', 'bob')):
        assert '>bob</span>' in other
