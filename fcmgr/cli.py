"""Command line for Firecracker Manager. Everything runs as the invoking user."""
import argparse
import contextlib
import os
import re
import shlex
import shutil
import socket
import signal
import subprocess
import sys
import time
import urllib.error
from . import core as c
from . import guest
from .templates import CLIPBOARD_MODES

def _configure_tui_worker_signals():
    """Keep long provisioning jobs alive if the curses frontend receives SIGHUP.

    The TUI owns explicit SIGTERM cleanup for its worker process group.  SIGHUP
    is therefore not a cancellation request and must not abort a rootless image
    transaction halfway through dpkg extraction.  Ignored dispositions survive
    exec(), so rootfs conversion helpers inherit this protection.
    """
    if os.environ.get('FCMGR_TUI_TASK') == '1' and hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

def wait_guest_ssh(m, timeout=120):
    """Wait for an authenticated SSH command, not merely the slirp host socket."""
    if m['network'] != 'nat': raise c.Error('SSH requires NAT networking')
    from . import rootless as backend
    shown=[0.0,'']
    def progress(n,last):             # after a failed attempt: a guest that answers at once needs no words
        if n==1:print('Waiting for authenticated guest SSH on 127.0.0.1:'+str(m['ssh_port'])+' ...',flush=True)
        line=(last or '').strip().splitlines()[-1:] or ['(no output)']
        if line[0]!=shown[1] or time.monotonic()-shown[0]>15:
            shown[0]=time.monotonic();shown[1]=line[0]
            print(f'  attempt {n}: {line[0][:160]}',flush=True)
    ok,last,attempts=backend._wait_ssh_ready(m,timeout,alive=lambda:backend.active(m['name']),progress=progress)
    if ok: return
    raise c.Error(backend.diagnose(m['name'],last,attempts,'Guest SSH authentication did not become ready'))

def ssh(name, root=False):
    """Log in as the VM's unprivileged login user, or as root with root=True."""
    from . import rootless as backend
    m=backend.load(name)
    if not backend.active(name): raise c.Error('Start the microVM first')
    wait_guest_ssh(m)
    if root or m.get('builder'):    # builder VMs only have root
        user='root'
    else:
        # The VM may not have its login user yet: create it now.
        backend.ensure_login_user(m)
        user=backend.login_user(m)
        print(f'Logging in as {user}. For a root shell: fcmgr ssh --root {name}',flush=True)
    return subprocess.run(backend._ssh_cmd(m,user=user),env=backend.ssh_env()).returncode

def _guest_account(m, root):
    """Wait until the VM answers; the account to use there."""
    from . import rootless as backend
    wait_guest_ssh(m)
    if root or m.get('builder'):return 'root'
    backend.ensure_login_user(m)
    return backend.login_user(m)

def execute(name, command, root=False):
    """Run one command in the guest. Its arguments arrive as they are; for pipes and the like, run a
    shell: fcmgr exec NAME sh -c '...'. Returns the command's exit status."""
    from . import rootless as backend
    if command[:1]==['--']:command=command[1:]         # some Python versions leave it in
    if not command: raise c.Error('Which command? For example: fcmgr exec '+name+' uname -a')
    m=backend.load(name)
    if not backend.active(name): raise c.Error('Start the microVM first')
    with contextlib.redirect_stdout(sys.stderr):       # stdout belongs to the command
        user=_guest_account(m,root)
    tty=sys.stdin.isatty() and sys.stdout.isatty()
    return subprocess.run(backend._ssh_cmd(m,shlex.join(command),user=user,opts=('-t' if tty else '-T',)),env=backend.ssh_env()).returncode

def copy(paths, root=False):
    """Copy files or directories between this computer and a guest, over SFTP. NAME:PATH is in the VM;
    a path there that doesn't start with / is relative to the login user's home."""
    from . import rootless as backend
    def split(text):
        name,colon,path=text.partition(':')
        return (name,path) if colon and c.NAME_RE.fullmatch(name) and not os.path.lexists(text) else (None,text)
    parts=[split(p) for p in paths];sources,(there,dest)=parts[:-1],parts[-1]
    froms={n for n,_ in sources}
    if len(paths)<2 or len(froms)!=1 or (there is None)==(froms=={None}):
        raise c.Error('One side must be in a VM and the other on this computer, for example:\n'
                      '  fcmgr cp notes.txt vm1:\n  fcmgr cp vm1:/etc/os-release .')
    name=there or froms.pop();m=backend.load(name)
    if not backend.active(name): raise c.Error(f'Start {name} first')
    for n,p in sources:
        if n is None and not os.path.lexists(p):raise c.Error('No such file: '+p)
    user=_guest_account(m,root)
    # The connection options of ssh, for scp in SFTP mode: no shell in the guest sees the paths.
    ssh_cmd=backend._ssh_cmd(m,user=user)
    options=['-P' if x=='-p' else x for x in ssh_cmd[1:-1]]
    # A full path, so that scp can't take a colon in a local name for a host.
    names=[f'{ssh_cmd[-1]}:{p}' if n else os.path.abspath(os.path.expanduser(p)) for n,p in parts]
    code=subprocess.run(['scp','-s','-r',*options,'--',*names],env=backend.ssh_env()).returncode
    if code: raise c.Error('Copying failed'+('' if code==1 else f' (scp exit {code})'))
    print(f'Copied {len(sources)} item{"s" if len(sources)>1 else ""} '
          +(f'to {name}:{dest or "~"} as {user}' if there else f'from {name} to {names[-1]}'),flush=True)
    return 0

def _viewer_supports_unix_socket(viewer):
    """TigerVNC 1.12+ connects to a Unix socket path given as the server."""
    try:
        out=subprocess.run([viewer,'-help'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                           text=True,timeout=5).stdout
    except (OSError,subprocess.SubprocessError):
        return False
    m=re.search(r'TigerVNC.*?v(\d+)\.(\d+)',out)
    return bool(m) and (int(m.group(1)),int(m.group(2)))>=(1,12)

def _vnc_socket_path(name):
    from . import rootless as backend
    backend.layout()
    path=backend.RUNTIME/f'vnc-{name}.sock'
    # sun_path is 108 bytes; fall back to TCP when the runtime dir is unusually deep.
    return path if len(str(path))<100 else None

def vnc(name, tunnel_only=False, port=None):
    from . import rootless as backend
    m=backend.load(name)
    if m['profile'] != 'desktop': raise c.Error('VNC requires a desktop-profile microVM')
    if not backend.active(name): raise c.Error('Start the microVM first')
    wait_guest_ssh(m)
    ssh_command = backend._ssh_cmd
    # The desktop belongs to the login user, and so does the tunnel (a VM
    # without the account gets it now, as with fcmgr ssh).
    backend.ensure_login_user(m)
    user=backend.validate_user(backend.login_user(m))
    home='/home/'+user
    # The service being "active" is not enough: wait until Xvnc listens. It does on a private
    # socket; a VM still running the desktop service of an older fcmgr (it gets the new one at
    # its next start) listens on port 5901 of guest loopback. Look rather than connect: Xvnc
    # counts every connection that drops before the handshake as a failed login.
    probe=("systemctl is-active --quiet fcmgr-vnc.service || exit 1; "
           f"if [ -S {guest.VNC_SOCKET} ]; then echo socket; "
           "elif ss -Hltn 'sport = :5901' | grep -q .; then echo port; else exit 1; fi")
    for attempt in range(45):
        readiness=subprocess.run(ssh_command(m,probe),stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL,text=True)
        if readiness.returncode == 0: break
        if attempt == 44:
            why=subprocess.run(ssh_command(m,'systemctl status fcmgr-vnc.service --no-pager -n 0 2>&1 | head -12; '
                                             'journalctl -u fcmgr-vnc.service -n 30 --no-pager 2>&1; ls -ld /tmp '+home+' 2>&1; '
                                             'tail -n 20 '+home+'/.vnc/*.log 2>&1; systemctl status systemd-logind.service --no-pager -n 15 2>&1 | head -25'),
                               stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=60).stdout
            raise c.Error('The guest VNC server is not listening inside the VM.\n'+why)
        time.sleep(1)
    if (readiness.stdout or '').strip()=='socket':
        target=guest.VNC_SOCKET
    else:
        target='127.0.0.1:5901'
        print(f'Note: {name} still runs the older desktop service, which any account in the guest can reach. '
              f'Restart the VM (fcmgr restart {name}) to move it to a private socket.',flush=True)
    viewer=next((x for x in ('xtigervncviewer','vncviewer','tigervncviewer') if shutil.which(x)),None)
    if not tunnel_only and not viewer:
        raise c.Error('Install tigervnc-viewer, or use vnc-tunnel on a headless host')
    if not tunnel_only and not os.environ.get('DISPLAY') and not os.environ.get('WAYLAND_DISPLAY'):
        raise c.Error('No desktop display detected. Use fcmgr vnc-tunnel NAME instead')
    # The guest VNC server has no password of its own: access control is the tunnel endpoint.
    # By default that is a Unix socket in the private runtime directory (mode 0600, created
    # by ssh), so other accounts on this host cannot reach the desktop. A TCP port on
    # 127.0.0.1 is used only when asked for (--port) or when the viewer is too old.
    sock=None
    if port is None and (tunnel_only or _viewer_supports_unix_socket(viewer)):
        sock=_vnc_socket_path(name)
    if sock is not None:
        try:sock.unlink()
        except FileNotFoundError:pass
        local=str(sock)
    else:
        with socket.socket() as s:
            s.bind(('127.0.0.1',port or 0))
            port=s.getsockname()[1]
        local=f'127.0.0.1:{port}'
        print(f'Note: the VNC tunnel listens on 127.0.0.1:{port}; other local accounts on this host can connect to it while it is open.',flush=True)
    clip=guest.viewer_clipboard_flags(m.get('clipboard','none'))
    cmd=ssh_command(m,user=user,tunnel=True)
    # The SSH tunnel is the only transport: VNC is not on any network, not even inside the guest.
    cmd=cmd[:-1]+['-N','-o','ExitOnForwardFailure=yes','-o','StreamLocalBindMask=0177',
                 '-L',f'{local}:{target}',cmd[-1]]
    # SIGTERM/SIGHUP (kill, closed terminal) must unwind through the finally block below,
    # otherwise the ssh child keeps the tunnel open after fcmgr is gone.
    def leave(signum, _frame): raise SystemExit(128+signum)
    previous={s:signal.signal(s,leave) for s in (signal.SIGTERM,signal.SIGHUP)}
    proc=subprocess.Popen(cmd,stderr=subprocess.PIPE,text=True)
    try:
        for _ in range(50):
            if proc.poll() is not None or (sock is not None and sock.is_socket()): break
            time.sleep(0.1)
        if sock is None: time.sleep(1)
        if proc.poll() is not None:
            raise c.Error('SSH tunnel failed: '+(proc.stderr.read() if proc.stderr else ''))
        if sock is not None and not sock.is_socket():
            raise c.Error('SSH tunnel did not create its socket: '+str(sock))
        print(f'Encrypted VNC tunnel active at {local}',flush=True)
        if tunnel_only:
            user=os.environ.get('USER') or 'YOURUSER'
            if sock is not None:
                print(f'From your WORKSTATION run: ssh -N -L 15901:{sock} {user}@THIS_HOST',flush=True)
            else:
                print(f'From your WORKSTATION run: ssh -N -L 15901:127.0.0.1:{port} {user}@THIS_HOST',flush=True)
            print('Then open your workstation VNC viewer at 127.0.0.1::15901. Ctrl+C closes this tunnel.',flush=True)
            print(f'Clipboard policy of this VM: {m.get("clipboard","none")} (enforced by the guest VNC server; for your viewer use: {" ".join(clip)})',flush=True)
            proc.wait()
            return proc.returncode
        return subprocess.run([viewer,*clip,local if sock is not None else f'127.0.0.1::{port}']).returncode
    finally:
        if proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=4)
            except subprocess.TimeoutExpired: proc.kill();proc.wait()
        if proc.stderr: proc.stderr.close()
        if sock is not None:
            try:sock.unlink()
            except OSError:pass
        for s,handler in previous.items(): signal.signal(s,handler)

def parser():
    p=argparse.ArgumentParser(prog='fcmgr',description='Offline-first Firecracker microVM TUI and CLI')
    p.add_argument('--version',action='version',version='Firecracker Manager '+c.VERSION)
    sub=p.add_subparsers(dest='cmd',required=True,metavar='COMMAND',title='commands',
                         description='fcmgr COMMAND --help shows the options of one.')
    q=sub.add_parser('list',help='your microVMs and their state')
    q.add_argument('--all',action='store_true',help='also the running Firecracker microVMs of other programs')
    q.add_argument('--json',action='store_true',help='machine-readable output')
    for action,what in (('tui','the full-screen interface'),
                        ('doctor','check what this computer has and what is missing'),
                        ('setup','download Firecracker, a guest kernel and Firecracker\'s Ubuntu image'),
                        ('install-firecracker','download the current Firecracker release'),
                        ('fetch-kernel','download a guest kernel from Firecracker\'s CI'),
                        ('bootstrap-report','why the last conversion of Firecracker\'s Ubuntu image failed')):
        sub.add_parser(action,help=what)
    q=sub.add_parser('create',help='make a new microVM')
    q.add_argument('name');q.add_argument('--profile',choices=['base','desktop'],default=None)
    q.add_argument('--os',dest='os_',default=None,help='debian-13 (default) | ubuntu-26.04 | arch; see: fcmgr os list')
    q.add_argument('--template',default=None,help='VM template (fcmgr template list); explicit options override it')
    q.add_argument('--storage',default=None,help='Directory for the disk images, e.g. /media/ssd/fcmgr (must exist)')
    q.add_argument('--clipboard',choices=list(CLIPBOARD_MODES),default=None,help='VNC clipboard policy (desktop profile; default none)')
    q.add_argument('--user',default=None,help='login user for fcmgr ssh and the desktop (default: your user name here); root stays available with ssh --root')
    q.add_argument('--lan',choices=list(c.LAN_MODES),default=None,help='may the guest reach your LAN and this host\'s services? (default: block)')
    q.add_argument('--sandbox',choices=list(c.SANDBOX_MODES),default=None,help='confine Firecracker to this VM\'s files (default: on)')
    q.add_argument('--vcpu',type=int,default=None);q.add_argument('--memory',type=int,default=None)
    q.add_argument('--disk',type=int,default=None,help='GiB; can be grown later with: fcmgr resize NAME GB');q.add_argument('--network',choices=['nat','none'],default=None)
    q.add_argument('--suite',default='ubuntu-ci',help=argparse.SUPPRESS)
    q.add_argument('--dns',default=None,help=argparse.SUPPRESS)
    q.add_argument('--uplink',default=None,help=argparse.SUPPRESS)
    q.add_argument('--host-access',choices=['deny','allow'],default='deny',help=argparse.SUPPRESS)
    for a,what in (('show','settings and state of a VM, as JSON'),('start','start a VM and wait until it answers'),
                   ('stop','shut a VM down'),('restart','stop, then start'),('delete','delete a stopped VM with its disks and snapshots'),
                   ('vnc','open the desktop of a VM in the VNC viewer'),('logs','follow the log of the VM\'s manager process'),
                   ('serial','follow what the guest prints on its console')):
        q=sub.add_parser(a,help=what);q.add_argument('name')
    q=sub.add_parser('ssh',help='log in to a running VM as its login user (or root with --root)')
    q.add_argument('name');q.add_argument('--root',action='store_true',help='log in as root, for system administration')
    q=sub.add_parser('exec',help='run one command in a running VM: fcmgr exec [--root] NAME COMMAND [ARG...]')
    q.add_argument('--root',action='store_true',help='run it as root');q.add_argument('name')
    q.add_argument('command',nargs=argparse.REMAINDER)
    q=sub.add_parser('cp',help='copy files between this computer and a running VM: fcmgr cp FILE... NAME:PATH or NAME:PATH... HERE')
    q.add_argument('--root',action='store_true',help='as root in the guest instead of the login user')
    q.add_argument('paths',nargs='+',metavar='PATH')
    q=sub.add_parser('ports',help='which ports of this computer lead to a VM');q.add_argument('name')
    q=sub.add_parser('port-add',help='let a port of this computer (127.0.0.1) lead to a port in the guest')
    q.add_argument('name');q.add_argument('ports',metavar='HOST:GUEST',help='for example 8080:80')
    q=sub.add_parser('port-remove',help='remove a port forward');q.add_argument('name');q.add_argument('port',type=int,metavar='HOST')
    q=sub.add_parser('clone',help='copy a stopped VM under a new name, with its own keys');q.add_argument('name');q.add_argument('new')
    q.add_argument('--storage',default=None,help='directory for its disks, or "default" (without this: where the original has them)')
    q=sub.add_parser('export',help='write a stopped VM to one file');q.add_argument('name')
    q.add_argument('file',nargs='?',help='file or directory (without this: NAME-DATE.fcmgr.tar.zst here)')
    q=sub.add_parser('import',help='make a VM from an exported file');q.add_argument('file')
    q.add_argument('--name',default=None,help='another name for it');q.add_argument('--storage',default=None,help='directory for its disks')
    q=sub.add_parser('config',help='change CPUs, memory, network, login user and more (stopped VMs)');q.add_argument('name');q.add_argument('--vcpu',type=int)
    q.add_argument('--memory',type=int);q.add_argument('--network',choices=['nat','none'])
    q.add_argument('--uplink',help=argparse.SUPPRESS)
    q.add_argument('--host-access',choices=['deny','allow'],help=argparse.SUPPRESS)
    q.add_argument('--boot-args',default=None,help='Extra kernel/systemd boot args (empty string clears)')
    q.add_argument('--clipboard',choices=list(CLIPBOARD_MODES),default=None,help='VNC clipboard policy (desktop profile)')
    q.add_argument('--disk',type=int,default=None,help='Grow the disk to this many GiB (VM must be stopped)')
    q.add_argument('--user',default=None,help='switch the login user (created at next start; the old account is kept)')
    q.add_argument('--lan',choices=list(c.LAN_MODES),default=None,help='block or allow the guest\'s access to your LAN and this host\'s services')
    q.add_argument('--sandbox',choices=list(c.SANDBOX_MODES),default=None,help='confine Firecracker to this VM\'s files')
    q.add_argument('--legacy-cgroups',action='store_true',help='Boot with systemd.unified_cgroup_hierarchy=0 (avoids systemd BPF probes)')
    q=sub.add_parser('diag',help='try the SSH connection and explain what fails');q.add_argument('name')
    q=sub.add_parser('repair',help='find and fix damage: settings, keys, disks, kernels, leftovers of interrupted commands')
    q.add_argument('name',nargs='?',help='one VM (default: everything)')
    q.add_argument('--no-copy',action='store_true',help='repair a damaged disk without keeping a copy of it first')
    q=sub.add_parser('selftest',help='boot kernel and disk once, read-only and without a network');q.add_argument('name');q.add_argument('--series',default=None);q.add_argument('--seconds',type=int,default=40);q.add_argument('--kernel');q.add_argument('--rootfs');q.add_argument('--init');q.add_argument('--append')
    q=sub.add_parser('kernel',help='list cached guest kernels or choose one for a VM')
    q.add_argument('name',nargs='?');q.add_argument('--series',default=None,help='follow this series, e.g. 6.1 or 6.18')
    q.add_argument('--use',default=None,help='stay on exactly this cached kernel file (rollback)')
    q.add_argument('--list',action='store_true',help='list cached kernels and the VMs using them')
    q=sub.add_parser('update',help='update Firecracker and guest kernels (and base images with --images)')
    q.add_argument('--check',action='store_true',help='only report what is out of date')
    q.add_argument('--images',action='store_true',help='also rebuild the Debian/Ubuntu/Arch base images')
    q.add_argument('--no-firecracker',action='store_true');q.add_argument('--no-kernel',action='store_true')
    q=sub.add_parser('upgrade',help='upgrade the packages inside a running VM');q.add_argument('name')
    q=sub.add_parser('legal',help='privacy policy, terms of use, legal notice, licence and credits')
    q.add_argument('doc',nargs='?',help='privacy | terms | notice | license | credits, or a licence text named in the credits, such as GPL-2.0')
    q.add_argument('--lang',choices=['en','it'],default=None,help='English or Italian (default: from your locale)')
    q=sub.add_parser('vnc-tunnel',help='only the tunnel to the desktop, for a viewer elsewhere');q.add_argument('name')
    q.add_argument('--port',type=int,default=None,help='Listen on 127.0.0.1:PORT instead of a private Unix socket')
    q=sub.add_parser('resize',help='grow the disk of a stopped VM');q.add_argument('name');q.add_argument('gb',type=int)
    q=sub.add_parser('move',help='move the disks of a stopped VM to another drive, or back');q.add_argument('name');q.add_argument('dest',help='Directory (e.g. /media/ssd/fcmgr) or "default" for the local data directory')
    q=sub.add_parser('os',help='list the guest systems, or build a base image again');q.add_argument('action',choices=['list','rebuild'])
    q.add_argument('os_id',nargs='?',help='for rebuild: debian-13, ubuntu-26.04 or arch')
    q=sub.add_parser('template',help='templates for new VMs: list, show, new, path, delete');ts=q.add_subparsers(dest='tcmd',required=True)
    ts.add_parser('list')
    for t_ in ('show','new','path','delete'):
        x=ts.add_parser(t_);x.add_argument('tname')
    q=sub.add_parser('disk-add',help='add a data disk to a stopped VM');q.add_argument('name');q.add_argument('label');q.add_argument('gb',type=int)
    q=sub.add_parser('disk-remove',help='delete an extra data disk and everything on it');q.add_argument('name');q.add_argument('label')
    q=sub.add_parser('snapshot',help='copy the disks of a stopped VM under a label');q.add_argument('name');q.add_argument('label')
    q=sub.add_parser('snapshots',help='list the snapshots of a VM and the space they take');q.add_argument('name')
    q=sub.add_parser('snapshot-delete',help='delete one snapshot');q.add_argument('name');q.add_argument('label')
    q=sub.add_parser('restore',help='put the disks back to a snapshot');q.add_argument('name');q.add_argument('label')
    q=sub.add_parser('autostart',help='start a VM when you log in (a systemd user unit)');q.add_argument('name');q.add_argument('enabled',choices=['on','off'])
    return p

def template_cmd(args):
    from . import templates as T
    if args.tcmd=='list':
        rows=T.list_templates()
        if not rows:print('No templates yet. Create one with: fcmgr template new NAME   (directory: '+str(T.templates_dir())+')')
        for n,os_id,prof,desc in rows:print(f'{n:<24} {os_id:<13} {prof:<8} {desc}')
    elif args.tcmd=='show':
        p=T.template_path(args.tname)
        if not p.is_file():raise c.Error('Unknown template: '+args.tname)
        print(p.read_text(encoding='utf-8',errors='replace'))
    elif args.tcmd=='new':
        p=T.create_skeleton(args.tname);print('Created',p);print('Edit it, then: fcmgr create NAME --template '+args.tname)
    elif args.tcmd=='path':print(T.template_path(args.tname))
    elif args.tcmd=='delete':T.delete_template(args.tname);print('Deleted template',args.tname,'(existing VMs are not affected)')
    return 0


def follow(path,lines=120):
    """tail -f for a log the guest writes to: control sequences are taken out, or a guest could
    send some to this terminal, and a log that was rotated or shortened is picked up again."""
    f=open(path,'rb')
    try:
        f.seek(max(0,os.fstat(f.fileno()).st_size-256*1024))
        text=f.read().decode('utf-8','replace')
        print(c.clean_text('\n'.join(text.splitlines()[-lines:])),flush=True)
        while True:
            block=f.read(65536)
            if block:
                print(c.clean_text(block.decode('utf-8','replace')),end='',flush=True);continue
            time.sleep(.3)
            try:
                now,mine=os.stat(path),os.fstat(f.fileno())
            except OSError:continue
            if now.st_ino!=mine.st_ino:f.close();f=open(path,'rb')
            elif now.st_size<f.tell():f.seek(0)
    finally:f.close()


def print_external(vms):
    from . import external
    print('\nOther Firecracker microVMs running here. fcmgr only shows them: use the program that started them.')
    if not vms:print('  (none)');return
    print(f'{"NAME":<25} {"STATE":<9} {"CPU":>3} {"RAM":>6}  {"UP":<13} {"PID":>8}  STARTED BY')
    for v in vms:
        by=v['manager'] or v['socket'] or 'unknown'
        print(f'{v["name"][:25]:<25} {v["state"].lower():<9} {v["vcpu"] or "-":>3} {v["memory"] or "-":>6}  '
              f'{external.uptime(v):<13} {v["pid"]:>8}  {by}'+('' if v['mine'] else f' (user {v["owner"]})'))

def list_json(everything):
    import json
    from . import external
    from . import rootless as backend
    rows=[]
    for n in backend.names():
        try:m=backend.status(n)
        except (c.Error,OSError) as ex:rows.append({'name':n,'state':'damaged','error':str(ex)});continue
        rows.append({'name':n,'state':m['status'],'profile':m['profile'],'os':None if m.get('incomplete') else backend.os_of(m),
                     'vcpu':m['vcpu'],'memory_mib':m['memory'],'disk_gib':m['disk'],'network':m['network'],
                     'lan':m.get('lan','block'),'sandbox':m.get('sandbox','on'),'ssh':m['ip'],
                     'forwards':backend.forwards_of(m)})
    out={'fcmgr':c.VERSION,'vms':rows}
    if everything:
        out['external']=[{k:v[k] for k in ('name','id','state','manager','pid','started','owner','vcpu','memory',
                                           'kernel','drives','network','socket','version')} for v in external.running()]
    print(json.dumps(out,indent=2))
    return 0

def nonroot_main(args):
    """Rootless operations belong to the invoking Unix account only."""
    from . import rootless as backend
    cmd=args.cmd
    if cmd=='tui':
        backend.layout()  # No privileged service or registration.
        from .tui import launch
        launch()
    elif cmd=='bootstrap-report':
        print(backend.bootstrap_report())
    elif cmd=='doctor':
        return 0 if backend.doctor() else 1
    elif cmd=='install-firecracker':backend.install_firecracker()
    elif cmd=='fetch-kernel':backend.fetch_kernel()
    elif cmd=='selftest':print(backend.selftest(args.name,args.series,max(10,min(600,args.seconds)),args.kernel,args.rootfs,args.init,args.append))
    elif cmd=='diag':print(backend.probe(args.name))
    elif cmd=='repair':
        from . import repair
        return 0 if repair.run(args.name,copy=not args.no_copy) else 1
    elif cmd=='kernel':
        if args.list or not args.name:
            for k,src,used in backend.kernel_list():print(f'{k:<36} {src:<30} {used}')
            if not args.name:return 0
        if args.name:backend.set_kernel(args.name,args.series,args.use)
    elif cmd=='update':
        from . import updates
        if args.check:updates.check()
        else:updates.update(firecracker=not args.no_firecracker,kernel=not args.no_kernel,images_=args.images)
    elif cmd=='upgrade':backend.upgrade(args.name)
    elif cmd=='legal':
        from . import legal
        lang=args.lang or legal.default_lang()
        print(legal.show(args.doc,lang) if args.doc else legal.index(lang))
    elif cmd=='setup':backend.setup_runtime()
    elif cmd=='list' and args.json:
        return list_json(args.all)
    elif cmd=='list':
        print(f'{"NAME":<25} {"STATE":<9} {"PROFILE":<9} {"OS":<13} {"CPU":>3} {"RAM":>6} {"DISK":>5}  IP')
        for n in backend.names():
            try:m=backend.status(n)
            except (c.Error,OSError) as ex:
                print(f'{n:<25} damaged   run: fcmgr repair {n}   ({str(ex).splitlines()[0][:90]})');continue
            print(f'{n:<25} {m["status"]:<9} {m["profile"]:<9} {backend.os_of(m) if not m.get("incomplete") else "-":<13} {m["vcpu"]:>3} {m["memory"]:>6} {m["disk"]:>5}  {m["ip"] or "-"}')
        from . import external
        if args.all:
            print_external(external.running())
        elif n_:=len(external.find()):
            print(f'{n_} more microVM{"s" if n_>1 else ""} of other programs {"are" if n_>1 else "is"} running here: '
                  'fcmgr list --all',file=sys.stderr)
    elif cmd=='create':
        backend.create(args.name,args.profile,args.vcpu,args.memory,args.disk,args.network,args.suite,args.dns,
                       args.uplink,args.host_access,os_=args.os_,template=args.template,storage=args.storage,
                       clipboard=args.clipboard,user=args.user,lan=args.lan,sandbox=args.sandbox)
    elif cmd=='move': backend.move(args.name,args.dest)
    elif cmd=='os' and args.action=='rebuild':
        from . import images
        if not args.os_id:raise c.Error('Which image? fcmgr os rebuild debian-13|ubuntu-26.04|arch')
        images.validate_os(args.os_id)
        backend.build_golden(args.os_id,force=True)
    elif cmd=='os':
        for k,label,state in backend.os_list():print(f'{k:<14} {label:<44} {state}')
        print('Fedora is not supported (the README says why).')
    elif cmd=='template': return template_cmd(args)
    elif cmd=='show':
        import json
        print(json.dumps(backend.status(args.name),indent=2))
    elif cmd=='start': backend.start(args.name)
    elif cmd=='stop': backend.stop(args.name)
    elif cmd=='restart': backend.stop(args.name); backend.start(args.name)
    elif cmd=='delete': backend.remove(args.name)
    elif cmd=='config': backend.set_config(args.name, cpu=args.vcpu,memory=args.memory,network=args.network,
                                         uplink=args.uplink, host_access=args.host_access,
                                         boot_args=('systemd.unified_cgroup_hierarchy=0' if args.legacy_cgroups else args.boot_args),
                                         clipboard=args.clipboard,disk=args.disk,user=args.user,
                                         lan=args.lan,sandbox=args.sandbox)
    elif cmd=='resize': backend.grow(args.name,args.gb)
    elif cmd=='disk-add': backend.add_disk(args.name,args.label,args.gb)
    elif cmd=='disk-remove': backend.remove_disk(args.name,args.label)
    elif cmd=='snapshots':
        rows=backend.snapshot_list(backend.load(args.name))
        if not rows:print(f'No snapshots of {args.name}. Make one with: fcmgr snapshot {args.name} LABEL')
        for s in rows:
            print(f'{s["label"]:<32}  {time.strftime("%Y-%m-%d %H:%M",time.localtime(s["made"]))}  {s["bytes"]/1024**3:7.2f} GiB')
    elif cmd=='snapshot-delete': backend.remove_snapshot(args.name,args.label)
    elif cmd=='snapshot': backend.snapshot(args.name,args.label)
    elif cmd=='restore': backend.restore(args.name,args.label)
    elif cmd=='autostart':
        from . import autostart
        autostart.switch(args.name,args.enabled=='on')
    elif cmd=='ports':
        from . import forwards
        forwards.show(args.name)
    elif cmd=='port-add':
        from . import forwards
        forwards.add(args.name,args.ports)
    elif cmd=='port-remove':
        from . import forwards
        forwards.remove(args.name,args.port)
    elif cmd=='clone':
        from . import portable
        portable.clone(args.name,args.new,args.storage)
    elif cmd=='export':
        from . import portable
        portable.export(args.name,args.file)
    elif cmd=='import':
        from . import portable
        portable.import_vm(args.file,args.name,args.storage)
    elif cmd=='exec': return execute(args.name,args.command,root=args.root)
    elif cmd=='cp': return copy(args.paths,root=args.root)
    elif cmd=='ssh': return ssh(args.name,root=args.root)
    elif cmd=='vnc': return vnc(args.name)
    elif cmd=='vnc-tunnel':
        if args.port is not None and not 1024 <= args.port <= 65535: raise c.Error('Port must be 1024..65535')
        return vnc(args.name,tunnel_only=True,port=args.port)
    elif cmd in ('logs','serial'):
        log=backend.vm_path(args.name)/('console.log' if cmd=='serial' else 'worker.log')
        if not log.is_file():raise c.Error('No log file: '+str(log))
        follow(log)
    return 0


def main(argv=None):
    _configure_tui_worker_signals()
    # VM directories, logs, keys and disk images are private to this user.
    os.umask(0o077)
    # Guests print any character; a terminal that can't show one gets a question mark, not an error.
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(errors='replace')
    c.complete_path()          # e2fsck and friends live in /sbin, which Debian leaves out of a user's PATH
    args=parser().parse_args(argv)
    try:
        # The installed manager is deliberately rootless-only. Package installation
        # may use sudo, but VM management must run as the login user so ownership,
        # storage and KVM access are never silently switched to a root backend.
        if os.geteuid() == 0:
            raise c.Error('Firecracker Manager is rootless-only. Run fcmgr as your regular user, without sudo.')
        return nonroot_main(args)
    except BrokenPipeError:            # fcmgr ... | head
        os.dup2(os.open(os.devnull,os.O_WRONLY),sys.stdout.fileno())
        return 141
    except (c.Error,OSError,ValueError,subprocess.SubprocessError) as ex:
        if os.environ.get('FCMGR_DEBUG'):raise
        network=isinstance(ex,urllib.error.URLError)
        print('ERROR:',('network problem: ' if network else '')+str(ex or type(ex).__name__),file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

if __name__=='__main__':
    sys.exit(main())
