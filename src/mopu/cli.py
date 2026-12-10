import argparse
import asyncio
import fcntl
import json
import os
from pathlib import Path
from .app import serve
from .mcp import stdio
from .paths import default_state


def main():
    parser = argparse.ArgumentParser(description='Local Android control console and agent-neutral MCP bridge')
    from . import __version__
    parser.add_argument('--version', action='version', version=__version__)
    parser.add_argument('--state', type=Path, default=default_state())
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('serve', help='Run the local console; prints its loopback URL')
    sub.add_parser('status', help='Read the local console state')
    preview = sub.add_parser('check-douyin-preview', help='Read back title, body and visible photo count without phone input')
    preview.add_argument('--request', type=Path, required=True, help='JSON with title, body and images in review order')
    resume = sub.add_parser('resume-douyin-preview', help='Checkpoint or restore an existing zero-delivery phone editor')
    resume.add_argument('phase', choices=('checkpoint','resume'))
    resume.add_argument('--agent', required=True)
    resume.add_argument('--task-id', required=True)
    resume.add_argument('--request', type=Path, required=True)
    resume.add_argument('--account', required=True)
    resume.add_argument('--owner-observation', type=Path)
    resume.add_argument('--known-title')
    work = sub.add_parser('check-douyin-work', help='Check a personal works search result without phone input')
    work.add_argument('--title', required=True)
    work.add_argument('--account', required=True)
    for check in (preview, work):
        source = check.add_mutually_exclusive_group(required=True)
        source.add_argument('--agent', help='Existing CLI client holding the phone lease')
        source.add_argument('--observation', type=Path, help='Captured phone_call response JSON with content blocks')
    call = sub.add_parser('call', help='Call any MCP tool with a persistent per-client identity; no custom bridge needed')
    call.add_argument('--agent', required=True, help='Unique identity per AI conversation')
    call.add_argument('--name')
    call.add_argument('tool', help='phone_look, phone_scope_start, phone_start, etc.; list prints tool schemas')
    call.add_argument('--json', default='{}', help='Arguments JSON, or @path, or - for stdin')
    request_control = sub.add_parser('request-control', help='Request control through the same broker after explicit user authorization; never auto-retry')
    request_control.add_argument('--agent', required=True)
    request_control.add_argument('--task-id', required=True)
    request_control.add_argument('--expected-generation', type=int, required=True)
    request_control.add_argument('--authorization-id', required=True)
    request_control.add_argument('--user-authorization', required=True)
    request_control.add_argument('--expected-head')
    request_control.add_argument('--queue-switch-authorization')

    publish = sub.add_parser('publish', help='Trusted publish worker entry: run a publish job on its own displays without taking the whole-phone lease')
    publish.add_argument('--request', type=Path, required=True, help='Signed review job with ordered local images')
    publish.add_argument('--agent', default='mopu-publish-worker', help='Stable worker identity')
    publish.add_argument('--name', default='Mopu发布worker')
    publish.add_argument('--json', action='store_true', help='Print one JSON result document')
    sub.add_parser('open', help='Start the local server if needed and open the console in your browser')
    sub.add_parser('url', help='Start the local server if needed and print its URL without opening a browser')
    desktop = sub.add_parser('install-app', help='Build an independent macOS app window')
    desktop.add_argument('--destination',type=Path,default=Path.home()/'Applications/Mopu.app')
    setup = sub.add_parser('setup',help='Bind one authorized USB phone and create a private configuration')
    for flag in ('adb','node','serial','scrcpy-server','mobile-mcp','operation-lock'):
        setup.add_argument('--'+flag)
    setup.add_argument('--install-dependencies',action='store_true',help='Download pinned scrcpy server and install pinned Mobile MCP privately')
    sub.add_parser('doctor',help='Check USB, private ADB, leases, screens and channels').add_argument('--json', action='store_true')
    task = sub.add_parser('do', help='Run one bounded, zero-send background task')
    task.add_argument('instruction')
    task.add_argument('--agent', default='mopu-do')
    task.add_argument('--task-id')
    high = sub.add_parser('run', help='Run a frozen Review Publisher task')
    high.add_argument('workflow', choices=['publish','probe'])
    high.add_argument('--draft')
    high.add_argument('--platform', choices=['xhs','douyin'])
    high.add_argument('--preview', action='store_true')
    install = sub.add_parser('runtime', help='Prepare, activate or roll back an isolated release')
    release = install.add_subparsers(dest='release_action', required=True)
    prep = release.add_parser('prepare')
    prep.add_argument('--version', required=True)
    prep.add_argument('--wheel', type=Path, required=True)
    prep.add_argument('--wheelhouse', type=Path, required=True)
    release.add_parser('activate').add_argument('--version', required=True)
    release.add_parser('rollback')
    sub.add_parser('launch-agent', help='Print the Mopu launchd plist without installing it').add_argument(
        '--probe', action='store_true', help='Print the daily zero-send probe plist')
    mcp = sub.add_parser('mcp', help='Expose phone tools to the agent that launched this process')
    mcp.add_argument('--agent', required=True, help='Stable unique client identity, e.g. codex-work')
    mcp.add_argument('--name', help='Display name, e.g. Codex')
    args = parser.parse_args()
    if args.command not in ('doctor', 'launch-agent'):
        args.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.command in ('do', 'run', 'runtime', 'launch-agent'):
        try:
            if args.command == 'do':
                from .multiscreen_cli import run
                asyncio.run(run(args))
            elif args.command == 'run':
                from .runner_client import probe, run
                if args.workflow == 'probe':
                    if args.draft or args.preview:
                        parser.error('run probe 不接受 --draft 或 --preview')
                    result = asyncio.run(probe(args.state, args.platform))
                else:
                    if not args.draft or not args.platform:
                        parser.error('run publish 需要 --draft 和 --platform')
                    result = asyncio.run(run(args.state, args.draft, args.platform, args.preview))
                print(json.dumps(result, ensure_ascii=False))
                if result.get('status') not in ('preview','published','processed'):
                    raise SystemExit(2)
            elif args.command == 'launch-agent':
                from .runtime import launch_agent, probe_launch_agent
                print((probe_launch_agent if args.probe else launch_agent)(args.state).decode(), end='')
            else:
                from .runtime import prepare, switch
                result = (prepare(args.state, args.version, args.wheel, args.wheelhouse)
                          if args.release_action == 'prepare' else
                          switch(args.state, getattr(args, 'version', None), rollback=args.release_action == 'rollback'))
                print(json.dumps(result, ensure_ascii=False))
        except (RuntimeError, ValueError, OSError, TimeoutError) as exc:
            parser.error(str(exc))
        return
    if args.command == 'doctor':
        from .doctor import report
        result = report(args.state)
        if args.json:
            print(json.dumps(result,ensure_ascii=False))
        else:
            for name, detail in result['rows'].items():
                print(f'{name}  {detail}')
        if not result['ready']:
            raise SystemExit(1)
        return
    if args.command == 'resume-douyin-preview':
        from .douyin_resume import run
        try:
            print(json.dumps(asyncio.run(run(args.state,args.agent,args)),ensure_ascii=False))
        except (RuntimeError,ValueError,OSError) as exc:
            parser.error(str(exc))
        return
    if args.command in ('check-douyin-preview', 'check-douyin-work'):
        from .client import call_tool
        from .douyin_preview import check_preview, check_work
        try:
            if args.observation:
                screen = json.loads(args.observation.read_text())
            else:
                screen = asyncio.run(call_tool(args.state, args.agent, args.agent, 'phone_call',
                                     {'name': 'mobile_list_elements_on_screen', 'arguments': {}}))
            if not isinstance(screen, dict) or screen.get('isError') or not isinstance(screen.get('content'), list):
                raise ValueError('需要有效的手机控件读数')
            if args.command == 'check-douyin-work':
                result = check_work(screen['content'], args.title, args.account)
            else:
                result = check_preview(screen['content'], json.loads(args.request.read_text()))
            print(json.dumps(result, ensure_ascii=False))
            if result['status'] == 'unverified':
                raise SystemExit(2)
        except (RuntimeError, ValueError, OSError) as exc: parser.error(str(exc))
        return
    if args.command == 'call':
        from .client import call_tool
        import sys
        try:
            raw = sys.stdin.read() if args.json == '-' else Path(args.json[1:]).read_text() if args.json.startswith('@') else args.json
            result = asyncio.run(call_tool(args.state, args.agent, args.name or args.agent, args.tool, json.loads(raw)))
            print(json.dumps(result, ensure_ascii=False))
        except (RuntimeError, ValueError, OSError) as exc: parser.error(str(exc))
        return
    if args.command == 'request-control':
        import aiohttp
        async def request():
            endpoint = json.loads((args.state/'endpoint.json').read_text())
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=65)) as session:
                async with session.post(endpoint['url']+'/api/request-control',
                        headers={'X-Phone-Token':endpoint['token']}, json={
                            'agent':args.agent, 'task_id':args.task_id,
                            'expected_generation':args.expected_generation,
                            'authorization_id':args.authorization_id,
                            'user_authorization':args.user_authorization,
                            **({'expected_head':args.expected_head, 'queue_switch_authorization':args.queue_switch_authorization} if args.queue_switch_authorization else {})}) as response:
                    result = await response.json()
                    if response.status != 200:
                        raise RuntimeError(result.get('error', 'Control request failed'))
                    return result
        try: print(json.dumps(asyncio.run(request()), ensure_ascii=False))
        except (RuntimeError, ValueError, OSError) as exc: parser.error(str(exc))
        return
    if args.command == 'setup':
        from .setup import configure
        try:
            result = configure(args.state,args)
            print(json.dumps(result,ensure_ascii=False,indent=2))
            if result.get('ready') is False: raise SystemExit(1)
        except (RuntimeError,OSError,ValueError) as exc: parser.error(str(exc))
        return
    if args.command == 'install-app':
        from .desktop import install_app
        install_app(args.state,args.destination)
        return
    if args.command == 'url':
        from .launcher import ensure_console
        print(ensure_console(args.state))
        return
    if args.command == 'open':
        from .launcher import open_console
        open_console(args.state)
        return
    if args.command == 'publish':
        from .publish_worker import run_review
        try:
            result = asyncio.run(run_review(args.state, json.loads(args.request.read_text()), args.agent))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result.get('status') not in ('published','draft','preview'):
                raise SystemExit(2)
        except (RuntimeError, ValueError, OSError, PermissionError) as exc: parser.error(str(exc))
        return
    if args.command == 'mcp':
        asyncio.run(stdio(args.state, args.agent, args.name or args.agent))
        return
    if args.command == 'status':
        import urllib.request
        endpoint = json.loads((args.state/'endpoint.json').read_text())
        req = urllib.request.Request(endpoint['url']+'/api/state', headers={'X-Phone-Token':endpoint['token']})
        with urllib.request.urlopen(req, timeout=5) as response: print(response.read().decode())
        return
    config_path = args.state/'config.json'
    if not config_path.exists():
        parser.error(f'Create {config_path} using config.example.json first')
    config = json.loads(config_path.read_text())
    for key in ('serial','adb','scrcpy_server','backend_command'):
        if not config.get(key): parser.error(f'Missing config: {key}')
    for key in ('adb','scrcpy_server'):
        if not Path(config[key]).is_file(): parser.error(f'File not found: {key}')
    with (args.state/'server.lock').open('a+') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: parser.error('The console is already running; use its endpoint.json URL')
        try: asyncio.run(serve(config, args.state))
        except KeyboardInterrupt: pass


if __name__ == '__main__': main()
