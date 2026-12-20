#!/usr/bin/env python3
"""Command-line interface for Soil, a local-first sourced memory server over MCP."""
import argparse
import json
import sys
import tempfile
import webbrowser
from pathlib import Path

from soil import __version__, server, store


def cmd_init(args):
    info = store.init_db(args.db, owner_name=args.owner, room_name=args.room)
    print(json.dumps(info, indent=2))


def cmd_add_agent(args):
    result = store.create_agent(args.db, name=args.name, handle=args.handle, role_name=args.role, days=args.days)
    if args.token_file:
        out = Path(args.token_file).expanduser()
        out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        out.write_text(result['token'] + '\n', encoding='utf-8')
        out.chmod(0o600)
        result['token_file'] = str(out)
        result['token'] = '<saved to token_file>'
    print(json.dumps(result, indent=2))


def cmd_serve(args):
    srv = server.serve(args.db, port=args.port, enable_ui=args.ui)
    host, port = srv.server_address
    print(f'Soil {__version__} listening on http://{host}:{port}/mcp')
    if args.ui:
        print(f'Inspector UI: http://{host}:{port}/')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nSoil stopped.')
    finally:
        srv.server_close()


def cmd_demo(args):
    with tempfile.TemporaryDirectory(prefix='soil-demo-') as tmp:
        db_path = Path(tmp) / 'soil.db'
        seeded = store.seed_demo(db_path)
        srv = server.serve(db_path, port=args.port, enable_ui=True)
        host, port = srv.server_address
        url = f'http://{host}:{port}/'
        print(f'Soil demo running at {url}')
        print(f'MCP endpoint: {url}mcp (room_id={seeded["room_id"]})')
        print(f'Demo collaborator token: {seeded["builder"]["token"]}')
        print('Press Control+C to stop. Sample data is removed on exit.')
        if args.open_browser:
            webbrowser.open(url)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print('\nDemo stopped.')
        finally:
            srv.server_close()


def cmd_search(args):
    data = store.overview(args.db, query=args.query, kind=args.kind, evidence=args.evidence)
    print(json.dumps(data['memories'], indent=2))


def cmd_status(args):
    data = store.overview(args.db)
    print(json.dumps({'room': data['room'], 'counts': data['counts'], 'agents': data['agents']}, indent=2))


def cmd_mcp_config(args):
    bridge = str(Path(__file__).resolve().parent / 'soil' / 'stdio.py')
    config = {
        'mcpServers': {
            'soil': {
                'command': sys.executable,
                'args': [bridge],
                'env': {
                    'SOIL_URL': f'http://127.0.0.1:{args.port}/mcp',
                    'SOIL_TOKEN_FILE': str(Path(args.token_file).expanduser()),
                },
            }
        }
    }
    print(json.dumps(config, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='soil', description='Local-first sourced memory server for AI agents.')
    parser.add_argument('--db', default=str(store.DB), help='Path to the Soil SQLite database.')
    sub = parser.add_subparsers(dest='command', required=True)

    p_init = sub.add_parser('init', help='Create a new Soil database.')
    p_init.add_argument('--owner', default='Owner')
    p_init.add_argument('--room', default='Soil')
    p_init.set_defaults(func=cmd_init)

    p_add = sub.add_parser('add-agent', help='Create an agent seat and issue a token once.')
    p_add.add_argument('name')
    p_add.add_argument('--handle', default=None)
    p_add.add_argument('--role', choices=('collaborator', 'reader'), default='collaborator')
    p_add.add_argument('--days', type=int, default=30)
    p_add.add_argument('--token-file', default=None)
    p_add.set_defaults(func=cmd_add_agent)

    p_serve = sub.add_parser('serve', help='Run the loopback MCP server.')
    p_serve.add_argument('--port', type=int, default=server.PORT)
    p_serve.add_argument('--ui', action='store_true', help='Serve the read-only local web inspector.')
    p_serve.set_defaults(func=cmd_serve)

    p_demo = sub.add_parser('demo', help='Run a temporary demo with sample memories and web UI.')
    p_demo.add_argument('--port', type=int, default=0)
    p_demo.add_argument('--open', dest='open_browser', action='store_true')
    p_demo.set_defaults(func=cmd_demo)

    p_search = sub.add_parser('search', help='Search memories using BM25.')
    p_search.add_argument('query')
    p_search.add_argument('--kind', choices=store.KINDS, default=None)
    p_search.add_argument('--evidence', choices=store.EVIDENCE, default=None)
    p_search.set_defaults(func=cmd_search)

    p_status = sub.add_parser('status', help='Show room, memory, revision, and agent counts.')
    p_status.set_defaults(func=cmd_status)

    p_cfg = sub.add_parser('mcp-config', help='Print an MCP stdio configuration snippet.')
    p_cfg.add_argument('--token-file', required=True)
    p_cfg.add_argument('--port', type=int, default=server.PORT)
    p_cfg.set_defaults(func=cmd_mcp_config)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == '__main__':
    main()
