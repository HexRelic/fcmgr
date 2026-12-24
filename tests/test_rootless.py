"""Rootless backend regression tests. Kernel/network processes mocked where necessary."""
import json
import os
from pathlib import Path
import tempfile
import unittest
import inspect
import socket
import threading
from unittest import mock
from fcmgr import rootless as r, cli

class RootlessTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix='fcmgr-test-')
        self.addCleanup(tmp.cleanup)
        self.data=Path(tmp.name)/'user-data'
        self.p=mock.patch.object(r,'DATA',self.data)
        self.p.start();self.addCleanup(self.p.stop)
        self.k=mock.patch.object(r,'KERNELS',self.data/'kernels')
        self.k.start();self.addCleanup(self.k.stop)
        self.b=mock.patch.object(r,'BIN',self.data/'bin'/'firecracker')
        self.b.start();self.addCleanup(self.b.stop)
        self.i=mock.patch.object(r,'IMAGES',self.data/'images')
        self.i.start();self.addCleanup(self.i.stop)
        r.layout()
        self.real_fsck=r._fsck_rootfs;self.real_virt_warning=r.virt_warning;self.real_detect=r.detect_hypervisor;self.real_fetch_kernel=r.fetch_kernel
        fk=mock.patch.object(r,'fetch_kernel',side_effect=r.Error('offline in tests'));fk.start();self.addCleanup(fk.stop)
        vp=mock.patch.object(r,'virt_warning',return_value=None);vp.start();self.addCleanup(vp.stop)
        dh=mock.patch.object(r,'detect_hypervisor',return_value=None);dh.start();self.addCleanup(dh.stop)
        fs=mock.patch.object(r,'_fsck_rootfs');fs.start();self.addCleanup(fs.stop)

    def make(self,name='vm1',net='nat'):
        p=r.vm_path(name);p.mkdir(mode=0o700)
        kernel=r.KERNELS/'vmlinux-mock';kernel.write_bytes(b'kernel')
        m={'rootless':True,'name':name,'profile':'base','network':net,'suite':'trixie',
           'kernel':str(kernel),'vcpu':1,'memory':1024,'disk':4,'ssh_port':23455,'extra_disks':[],
           'host_access':'deny','uplink':None,'user':'alice','user_ready':True}
        r.save(m)
        return m,p

    def test_namespace_root_is_not_host_root(self):
        self.make()
        with mock.patch.object(os,'geteuid',return_value=0), \
             mock.patch.object(Path,'read_text',return_value='0 1000 1\n'), \
             mock.patch.object(r,'_inner',return_value=0):
            self.assertEqual(r.main(['inner','vm1']),0)
        with mock.patch.object(os,'geteuid',return_value=0), \
             mock.patch.object(Path,'read_text',return_value='0 0 4294967295\n'), \
             mock.patch.object(r,'_inner',return_value=0):
            with self.assertRaises(r.Error):r.main(['inner','vm1'])

    def test_rootless_paths_are_user_local(self):
        m,p=self.make()
        self.assertEqual(r.names(),['vm1'])
        self.assertTrue(str(p).startswith(str(self.data)))
        self.assertEqual(r.meta_path('vm1').stat().st_mode & 0o777,0o600)
        self.assertEqual(r.status('vm1')['status'],'stopped')
        self.assertEqual(r.status('vm1')['ip'],'127.0.0.1:23455')

    def test_incomplete_vm_is_visible_and_deletable(self):
        p=r.vm_path('vm1');p.mkdir(mode=0o700)
        (p/'ssh').write_text('partial')
        self.assertEqual(r.names(),['vm1'])
        m=r.status('vm1')
        self.assertEqual(m['status'],'incomplete')
        self.assertTrue(m['incomplete'])
        r.remove('vm1')
        self.assertFalse(p.exists())

    def test_retry_quarantines_interrupted_vm_directory(self):
        p=r.vm_path('vm1');p.mkdir(mode=0o700)
        (p/'partial-marker').write_text('keep me')
        recovered=r._quarantine_incomplete('vm1')
        self.assertIsNotNone(recovered)
        self.assertFalse(p.exists())
        self.assertEqual((recovered/'partial-marker').read_text(),'keep me')
        self.assertTrue(str(recovered).startswith(str(self.data/'recovery')))

    def test_create_reuses_incomplete_name_after_quarantine(self):
        p=r.vm_path('vm1');p.mkdir(mode=0o700)
        (p/'partial-marker').write_text('old build')
        kernel=r.KERNELS/'vmlinux-mock';kernel.parent.mkdir(parents=True,exist_ok=True);kernel.write_bytes(b'kernel')
        r.BIN.parent.mkdir(parents=True,exist_ok=True);r.BIN.write_bytes(b'firecracker')
        class Result:
            returncode=0
            stdout=''
        def fake_run(*args,**kwargs):
            if args and os.path.basename(str(args[0]))=='ssh-keygen':
                target=Path(args[args.index('-f')+1])
                target.write_text('private');target.with_suffix(target.suffix+'.pub').write_text('public')
            return Result()
        image=r.IMAGES/'ubuntu-24.04-test.squashfs';image.parent.mkdir(parents=True,exist_ok=True);image.write_bytes(b'image')
        with mock.patch.object(r,'runtime_state',return_value={}), \
             mock.patch.object(r,'_find_kernel',return_value=kernel), \
             mock.patch.object(r,'_find_ci_rootfs',return_value=image), \
             mock.patch.object(r,'_port_for',return_value=22345), \
             mock.patch.object(r,'run',side_effect=fake_run), \
             mock.patch.object(r,'_build_guest_image',side_effect=RuntimeError('stop after retry')):
            with self.assertRaisesRegex(RuntimeError,'stop after retry'):
                r.create('vm1',network='none',os_='ubuntu-24.04')
        recovered=list((self.data/'recovery').glob('vm1-*-incomplete*'))
        self.assertEqual(len(recovered),1)
        self.assertEqual((recovered[0]/'partial-marker').read_text(),'old build')

    def test_complete_vm_is_never_quarantined(self):
        self.make('vm1')
        with self.assertRaisesRegex(r.Error,'already exists'):
            r._quarantine_incomplete('vm1')
        self.assertTrue(r.meta_path('vm1').exists())

    def test_pending_metadata_describes_interrupted_vm(self):
        p=r.vm_path('vm1');p.mkdir(mode=0o700)
        pending={'name':'vm1','profile':'desktop','vcpu':3,'memory':4096,'disk':20,
                 'network':'nat','suite':'trixie','ssh_port':2222}
        (p/'pending.json').write_text(json.dumps(pending))
        m=r.status('vm1')
        self.assertEqual(m['status'],'incomplete')
        self.assertEqual(m['profile'],'desktop')
        self.assertEqual(m['vcpu'],3)
        self.assertEqual(m['disk'],20)

    def test_reject_invalid_names_and_symlink_metadata(self):
        for name in ('../foo','AbC','a'*26):
            with self.assertRaises(r.Error):r.vm_path(name)
        m,p=self.make()
        (p/'meta.json').unlink()
        (p/'meta.json').symlink_to('/etc/passwd')
        with self.assertRaises(r.Error):r.load('vm1')

    def test_vm_config_only_uses_owned_paths(self):
        m,p=self.make()
        cfg=r.fc_config(m)
        self.assertEqual(cfg['network-interfaces'][0]['host_dev_name'],'fc0')
        self.assertEqual(cfg['network-interfaces'][0]['guest_mac'],r.MAC)
        self.assertTrue(cfg['drives'][0]['path_on_host'].startswith(str(p)))
        m['network']='none'
        self.assertNotIn('network-interfaces',r.fc_config(m))

    def test_ssh_enforces_local_forwarding_and_key(self):
        m,p=self.make()
        args=r._ssh_cmd(m)
        self.assertIn('127.0.0.1',args[-1])
        self.assertIn('-p',args)
        self.assertIn(str(p/'ssh'),args)
        self.assertEqual(args[args.index('-p')+1],'23455')

    def test_user_cli_list_needs_no_sudo(self):
        self.make()
        with mock.patch.object(os,'geteuid',return_value=1000),mock.patch.object(r,'active',return_value=False):
            self.assertEqual(cli.main(['list']),0)
            self.assertEqual(cli.main(['show','vm1']),0)

    def test_config_edit_fails_closed(self):
        m,p=self.make()
        with self.assertRaises(r.Error):r.set_config('vm1',host_access='allow')
        self.assertEqual(r.load('vm1')['host_access'],'deny')
        with self.assertRaises(r.Error):r.set_config('vm1',uplink='eth0')
        r.set_config('vm1',cpu=3,memory=2048,network='none')
        self.assertEqual(r.load('vm1')['vcpu'],3)

    def test_privileged_admin_commands_are_not_in_the_cli(self):
        with self.assertRaises(SystemExit) as e:
            cli.parser().parse_args(['enable-user','anyone'])
        self.assertEqual(e.exception.code,2)
        with self.assertRaises(SystemExit) as e:
            cli.parser().parse_args(['grant','vm1','anyone'])
        self.assertEqual(e.exception.code,2)

    def test_root_invocation_is_rejected_instead_of_switching_backend(self):
        with mock.patch.object(os,'geteuid',return_value=0):
            self.assertEqual(cli.main(['list']),1)

    def test_snapshot_label_rejected_before_io(self):
        self.make()
        for bad in ('../oops','a'*33,''):
            with self.assertRaises(r.Error):r.snapshot('vm1',bad)

    def test_rootless_packages_do_not_depend_on_mmdebstrap_or_uidmap(self):
        text=(Path(__file__).resolve().parents[1]/'packaging'/'build_native.py').read_text()
        line=next(x for x in text.splitlines() if x.startswith('DEB_DEPS ='))
        self.assertNotIn('mmdebstrap',line)
        self.assertNotIn('uidmap',line)
        self.assertIn('fakeroot',line)
        self.assertIn('squashfs-tools',line)

    def test_package_installs_no_root_service(self):
        deb=Path(__file__).parents[1]/'packaging/debian/postinst'
        arch=Path(__file__).parents[1]/'packaging/arch/firecracker-manager.install'
        for path in (deb,arch):
            text=path.read_text()
            self.assertNotIn('enable --now fcmgr.socket',text)
            self.assertNotIn('usermod',text)

    def test_real_offline_disk_snapshot(self):
        m,p=self.make(net='none')
        (p/'rootfs.ext4').write_bytes(b'one')
        r.snapshot('vm1','s0')
        (p/'rootfs.ext4').write_bytes(b'two')
        r.restore('vm1','s0')
        self.assertEqual((p/'rootfs.ext4').read_bytes(),b'one')

    def test_rootfs_conversion_injects_public_client_key_and_unique_host_key(self):
        with tempfile.TemporaryDirectory() as td:
            text=r._rootfs_conversion_script(Path(td)).read_text()
        self.assertIn('authorized_keys',text)
        self.assertIn('pub=$3',text)
        self.assertNotIn('priv=$',text.lower())
        self.assertNotIn('cp "$tree/../ssh"',text.lower())
        self.assertIn('ssh_host_*',text)
        self.assertIn('ssh-keygen -q -t ed25519',text)
        self.assertNotIn('fcmgr-hostkeys.service',text)
        self.assertIn('/etc/machine-id',text)
        self.assertIn('PubkeyAuthentication yes',text)
        self.assertIn('multi-user.target.wants/ssh.service',text)
        self.assertIn("upstream CI rootfs does not contain ssh.service",text)

    def test_rootless_inbound_ssh_uses_userspace_relay_not_dnat(self):
        text=inspect.getsource(r._inner)
        self.assertIn('_start_tcp_relay',text)
        self.assertNotIn('PREROUTING',text)
        self.assertNotIn('DNAT',text)

    def test_userspace_tcp_relay_forwards_bidirectionally(self):
        target=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        target.bind(('127.0.0.1',0));target.listen(1)
        target_port=target.getsockname()[1]
        done=threading.Event()
        def echo():
            try:
                conn,_=target.accept()
                with conn:
                    data=conn.recv(64)
                    conn.sendall(b'echo:'+data)
            finally:
                target.close();done.set()
        threading.Thread(target=echo,daemon=True).start()
        relay=r._start_tcp_relay('127.0.0.1',0,'127.0.0.1',target_port)
        try:
            relay_port=relay[0].getsockname()[1]
            with socket.create_connection(('127.0.0.1',relay_port),timeout=3) as c:
                c.sendall(b'test')
                self.assertEqual(c.recv(64),b'echo:test')
        finally:
            r._stop_tcp_relay(relay)
        self.assertTrue(done.wait(2))

    def test_slirp_api_half_closes_request_before_reading_response(self):
        events=[]
        class Sock:
            def __enter__(self): return self
            def __exit__(self,*a): pass
            def settimeout(self,n): events.append(('timeout',n))
            def connect(self,path): events.append(('connect',path))
            def sendall(self,data): events.append(('send',data))
            def shutdown(self,how): events.append(('shutdown',how))
            def recv(self,n):
                if any(x[0]=='recv' for x in events): return b''
                events.append(('recv',n));return b'{"return":{"id":1}}'
        with mock.patch.object(r.socket,'socket',return_value=Sock()):
            r._slirp_hostfwd(Path('/tmp/slirp.sock'),23456)
        kinds=[x[0] for x in events]
        self.assertLess(kinds.index('shutdown'),kinds.index('recv'))
        self.assertEqual(next(x[1] for x in events if x[0]=='shutdown'),r.socket.SHUT_WR)


    def test_ssh_readiness_retries_slirp_resets_until_authenticated(self):
        m,p=self.make()
        class Result:
            def __init__(self,code,out): self.returncode=code; self.stdout=out
        responses=[
            Result(255,'kex_exchange_identification: read: Connection reset by peer'),
            Result(255,'ssh: connect to host 127.0.0.1 port 23455: Connection refused'),
            Result(0,''),
        ]
        calls=[]
        def fake_run(cmd,**kwargs):
            calls.append(cmd)
            return responses.pop(0)
        with mock.patch.object(r.subprocess,'run',side_effect=fake_run),              mock.patch.object(r.time,'sleep',return_value=None):
            ok,last,attempts=r._wait_ssh_ready(m,timeout=30)
        self.assertTrue(ok)
        self.assertEqual(attempts,3)
        self.assertEqual(len(calls),3)
        self.assertIn('BatchMode=yes',calls[0])
        self.assertIn('ConnectionAttempts=1',calls[0])
        self.assertEqual(calls[0][-1],'true')

    def test_ssh_readiness_does_not_treat_open_slirp_socket_as_ready(self):
        m,p=self.make()
        class Result:
            returncode=255
            stdout='kex_exchange_identification: read: Connection reset by peer'
        ticks=iter([0,0,2,2,4,4,6])
        with mock.patch.object(r.subprocess,'run',return_value=Result()),              mock.patch.object(r.time,'sleep',return_value=None),              mock.patch.object(r.time,'monotonic',side_effect=lambda: next(ticks,99)):
            ok,last,attempts=r._wait_ssh_ready(m,timeout=3)
        self.assertFalse(ok)
        self.assertIn('Connection reset by peer',last)
        self.assertGreaterEqual(attempts,1)

    def test_worker_version_file_marks_runtime_generation(self):
        m,p=self.make()
        self.assertIsNone(r.worker_version('vm1'))
        (p/'worker.version').write_text('0.1.12\n')
        self.assertEqual(r.worker_version('vm1'),'0.1.12')

    def test_start_replaces_worker_from_previous_manager_version(self):
        m,p=self.make()
        (p/'rootfs.ext4').write_bytes(b'fs')
        (p/'worker.version').write_text('0.1.12\n')
        class Proc:
            returncode=None
            def __init__(self,*args,**kwargs):
                (p/'api.sock').write_text('socket-marker')
            def poll(self):return None
        which=lambda name: '/bin/true'
        active_calls=iter([True, True])
        with mock.patch.object(r,'active',side_effect=lambda name: next(active_calls,True)),              mock.patch.object(r,'stop') as stop,              mock.patch.object(r,'_which',side_effect=which),              mock.patch.object(r,'userns_problem',return_value=None),              mock.patch.object(r.os,'access',return_value=True),              mock.patch.object(r.subprocess,'Popen',side_effect=Proc),              mock.patch.object(r,'_wait_ssh_ready',return_value=(True,'',1)),              mock.patch.object(r,'_configure_guest'):
            r.start('vm1')
        stop.assert_called_once_with('vm1')

    def test_start_running_vm_resumes_provisioning(self):
        m,p=self.make()
        m['profile']='desktop';m['desktop_ready']=False;r.save(m)
        (p/'rootfs.ext4').write_bytes(b'fs')
        (p/'worker.version').write_text(r.VERSION+'\n')
        with mock.patch.object(r,'active',return_value=True),              mock.patch.object(r,'_wait_ssh_ready',return_value=(True,'',2)) as wait,              mock.patch.object(r,'_configure_guest') as net,              mock.patch.object(r,'_provision_desktop') as desktop:
            r.start('vm1')
        wait.assert_called_once()
        net.assert_called_once()
        desktop.assert_called_once()

    def test_worker_inherits_xdg_dirs(self):
        m,p=self.make();(p/'rootfs.ext4').write_bytes(b'fs')
        seen={};act=iter([False])
        class Proc:
            returncode=None
            def __init__(self,cmd,**kw):
                seen.update(kw['env']);(p/'api.sock').write_text('x')
            def poll(self):return None
        with mock.patch.dict(os.environ,{'XDG_DATA_HOME':'/x/data','XDG_RUNTIME_DIR':'/x/run'}), \
             mock.patch.object(r,'active',side_effect=lambda n:next(act,True)), \
             mock.patch.object(r,'_which',side_effect=lambda n:'/bin/true'), \
             mock.patch.object(r,'userns_problem',return_value=None), \
             mock.patch.object(r.os,'access',return_value=True), \
             mock.patch.object(r.subprocess,'Popen',side_effect=Proc), \
             mock.patch.object(r,'_wait_ssh_ready',return_value=(True,'',1)), \
             mock.patch.object(r,'_configure_guest'):
            r.start('vm1')
        self.assertEqual(seen['XDG_DATA_HOME'],'/x/data')
        self.assertEqual(seen['XDG_RUNTIME_DIR'],'/x/run')

    def test_start_reports_worker_death_immediately_with_diagnostics(self):
        m,p=self.make();(p/'rootfs.ext4').write_bytes(b'fs')
        class Proc:
            returncode=1
            def __init__(self,*a,**k):
                (p/'console.log').write_text('Error: Open tap device failed: Operation not permitted\n')
            def poll(self):return 1
        with mock.patch.object(r,'active',return_value=False), \
             mock.patch.object(r,'_which',side_effect=lambda n:'/bin/true'), \
             mock.patch.object(r,'userns_problem',return_value=None), \
             mock.patch.object(r.os,'access',return_value=True), \
             mock.patch.object(r.subprocess,'Popen',side_effect=Proc):
            with self.assertRaises(r.Error) as ctx:
                r.start('vm1')
        text=str(ctx.exception)
        self.assertIn('Worker exited during start-up (code 1)',text)
        self.assertIn('HINT: Firecracker could not attach TAP',text)
        self.assertTrue((p/'last-failure.txt').is_file())

    def test_diagnose_filters_slirp_noise_and_orders_hints_first(self):
        m,p=self.make()
        (p/'worker.log').write_text('sent tapfd=6 for tap0\nreceived tapfd=6\napifd event\n'
            'api_handler: got request: {}\nrelay: guest 172.16.0.2:22 unreachable: [Errno 113] No route to host\n')
        (p/'console.log').write_text('\x1b[0m[    1.0] IP-Config: no network\n')
        with mock.patch.object(r,'active',return_value=True):
            text=r.diagnose('vm1','Connection reset')
        self.assertNotIn('tapfd',text);self.assertNotIn('api_handler',text);self.assertNotIn('\x1b',text)
        self.assertLess(text.index('HINT:'),text.index('Last SSH error'))
        self.assertIn('guest NIC is not up',text)

    def test_ssh_wait_stops_when_worker_dies(self):
        m,p=self.make()
        with mock.patch.object(r.subprocess,'run') as run:
            ok,last,attempts=r._wait_ssh_ready(m,30,alive=lambda:False)
        self.assertFalse(ok);self.assertEqual(attempts,0);run.assert_not_called()

    def test_relay_bind_retries_until_interface_address_exists(self):
        import errno
        real=socket.socket
        calls={'n':0}
        class S(real):
            def bind(self,addr):
                calls['n']+=1
                if calls['n']<3:raise OSError(errno.EADDRNOTAVAIL,'nope')
                return super().bind(('127.0.0.1',0))
        with mock.patch.object(r.socket,'socket',S):
            relay=r._start_tcp_relay('10.0.2.100',2222,'127.0.0.1',9)
        try:self.assertEqual(calls['n'],3)
        finally:r._stop_tcp_relay(relay)

    def test_kernel_selection_prefers_validated_series_over_newest(self):
        for n in ('vmlinux-6.1.155-ci-v1.15','vmlinux-5.10.245-ci-v1.15','vmlinux-6.18.51-ci-v1.16'):
            (r.KERNELS/n).write_bytes(b'k')
        self.assertEqual(r._find_kernel().name,'vmlinux-6.1.155-ci-v1.15')
        self.assertEqual(r._find_kernel('6.18').name,'vmlinux-6.18.51-ci-v1.16')
        (r.KERNELS/'vmlinux-6.1.155-ci-v1.15').unlink()
        self.assertEqual(r._find_kernel().name,'vmlinux-6.18.51-ci-v1.16')  # last resort only

    def test_release_kernels_beat_legacy_dated_cache_even_when_legacy_sorts_higher(self):
        for n in ('vmlinux-6.1.188-20261008-40f3a48','vmlinux-6.1.155-ci-v1.15'):
            (r.KERNELS/n).write_bytes(b'k')
        self.assertEqual(r._find_kernel('6.1').name,'vmlinux-6.1.155-ci-v1.15')
        self.assertEqual(r._find_kernel('6.1',trusted=True).name,'vmlinux-6.1.155-ci-v1.15')
        (r.KERNELS/'vmlinux-6.1.155-ci-v1.15').unlink()
        self.assertIsNone(r._find_kernel('6.1',trusted=True))
        self.assertEqual(r._find_kernel('6.1').name,'vmlinux-6.1.188-20261008-40f3a48')

    def test_rootfs_prefers_release_artifact(self):
        for n in ('ubuntu-24.04-20261008-x.squashfs','ubuntu-24.04-ci-v1.15.squashfs'):
            (r.IMAGES/n).write_bytes(b'i')
        self.assertEqual(r._find_ci_rootfs().name,'ubuntu-24.04-ci-v1.15.squashfs')
        (r.IMAGES/'ubuntu-24.04-ci-v1.15.squashfs').unlink()
        self.assertIsNone(r._find_ci_rootfs(trusted=True))

    def _fake_bucket(self,fw=(1,16)):
        base='firecracker-ci/'
        tree={base:['firecracker-ci/20261008-40f3a4819490-0/','firecracker-ci/v1.14/','firecracker-ci/v1.15/','firecracker-ci/v1.15-vmclock/','firecracker-ci/v1.16/','firecracker-ci/acpi/'],
              'firecracker-ci/v1.16/x86_64/':['firecracker-ci/v1.16/x86_64/vmlinux-6.18.2','firecracker-ci/v1.16/x86_64/ubuntu-24.04.squashfs'],
              'firecracker-ci/v1.15/x86_64/':['firecracker-ci/v1.15/x86_64/vmlinux-5.10.245','firecracker-ci/v1.15/x86_64/vmlinux-6.1.155',
                 'firecracker-ci/v1.15/x86_64/vmlinux-6.1.155.config','firecracker-ci/v1.15/x86_64/ubuntu-24.04.squashfs'],
              'firecracker-ci/v1.14/x86_64/':['firecracker-ci/v1.14/x86_64/vmlinux-6.1.141','firecracker-ci/v1.14/x86_64/ubuntu-24.04.squashfs']}
        def keys(prefix,delimiter=None):
            if prefix in tree:return tree[prefix]
            return [k for v in tree.values() for k in v if k.startswith(prefix)]
        return mock.patch.object(r,'_s3_keys',side_effect=keys),mock.patch.object(r,'_firecracker_minor',return_value=fw),mock.patch('platform.machine',return_value='x86_64')

    def test_ci_release_picks_highest_release_not_newer_than_firecracker_with_assets(self):
        a,b,cc=self._fake_bucket((1,16))
        with a,b,cc:self.assertEqual(r._ci_release('x86_64','6.1'),'v1.15')   # v1.16 lacks 6.1
        a,b,cc=self._fake_bucket((1,14))
        with a,b,cc:self.assertEqual(r._ci_release('x86_64','6.1'),'v1.14')
        a,b,cc=self._fake_bucket((1,16))
        with a,b,cc:self.assertEqual(r._ci_release('x86_64','6.18'),'v1.16')

    def test_ci_release_override_and_validation(self):
        with mock.patch.dict(os.environ,{'FCMGR_CI_DIR':'v1.14'}):self.assertEqual(r._ci_release('x86_64','6.1'),'v1.14')
        with mock.patch.dict(os.environ,{'FCMGR_CI_DIR':'../x'}),self.assertRaises(r.Error):r._ci_release('x86_64','6.1')

    def test_fetch_kernel_uses_release_dir_and_tags_cache_name(self):
        a,b,cc=self._fake_bucket((1,16))
        def dl(url,dst):
            self.assertIn('/firecracker-ci/v1.15/x86_64/vmlinux-6.1.155',url);Path(dst).write_bytes(b'k'*(1024*1024+1))
        with a,b,cc,mock.patch.object(r,'_download',side_effect=dl):
            k=self.real_fetch_kernel('6.1')
        self.assertEqual(k.name,'vmlinux-6.1.155-ci-v1.15');self.assertTrue(r._trusted(k))

    def test_fetch_rootfs_uses_same_release_dir(self):
        a,b,cc=self._fake_bucket((1,16))
        def dl(url,dst):
            self.assertIn('/firecracker-ci/v1.15/x86_64/ubuntu-24.04.squashfs',url);Path(dst).write_bytes(b'i'*(10*1024*1024+1))
        with a,b,cc,mock.patch.object(r,'_download',side_effect=dl):
            f=r.fetch_ci_rootfs()
        self.assertEqual(f.name,'ubuntu-24.04-ci-v1.15.squashfs')

    def test_kernel_oops_gets_kernel_switch_hint(self):
        m,p=self.make()
        (p/'console.log').write_text('BUG: kernel NULL pointer dereference\nRIP: bpf_check+0xe9\nKernel panic - not syncing: Attempted to kill init!\n')
        with mock.patch.object(r,'active',return_value=True):
            text=r.diagnose('vm1')
        self.assertIn('--init /bin/sh',text);self.assertNotIn('mismatch or corrupt',text)
        self.assertIn('Guest kernel: vmlinux-mock',text)

    def test_set_kernel_switches_stopped_vm(self):
        m,p=self.make()
        k=r.KERNELS/'vmlinux-6.1.155-ci-v1.15';k.write_bytes(b'k')
        r.set_kernel('vm1','6.1')
        self.assertEqual(r.load('vm1')['kernel'],str(k))

    def test_start_migrates_unpinned_vm_to_validated_kernel_series(self):
        m,p=self.make();(p/'rootfs.ext4').write_bytes(b'fs')
        old=r.KERNELS/'vmlinux-6.18.51-x';old.write_bytes(b'k');m['kernel']=str(old);r.save(m)
        new=r.KERNELS/'vmlinux-6.1.155-ci-v1.15';new.write_bytes(b'k')
        act=iter([False])
        class Proc:
            returncode=None
            def __init__(self,*a,**k):(p/'api.sock').write_text('x')
            def poll(self):return None
        with mock.patch.object(r,'active',side_effect=lambda n:next(act,True)), \
             mock.patch.object(r,'_which',side_effect=lambda n:'/bin/true'), \
             mock.patch.object(r,'userns_problem',return_value=None), \
             mock.patch.object(r.os,'access',return_value=True), \
             mock.patch.object(r.subprocess,'Popen',side_effect=Proc), \
             mock.patch.object(r,'_wait_ssh_ready',return_value=(True,'',1)), \
             mock.patch.object(r,'_configure_guest'):
            r.start('vm1')
        self.assertEqual(r.load('vm1')['kernel'],str(new))
        self.assertIn(str(new),(p/'config.json').read_text())
        # an explicit pin is respected
        (r.KERNELS/'vmlinux-6.18.51-ci-v1.16').write_bytes(b'k')
        r.set_kernel('vm1','6.18')
        self.assertTrue(r.load('vm1')['kernel_pinned'])

    def test_diagnose_includes_kernel_banner_and_first_fault(self):
        m,p=self.make()
        (p/'console.log').write_text('[0.0] Linux version 6.18.51 (x)\n'+'ok\n'*40+'BUG: kernel NULL pointer dereference\nRIP: bpf_check+0xe9\n'+'tail\n'*40)
        with mock.patch.object(r,'active',return_value=True):
            text=r.diagnose('vm1')
        self.assertIn('Kernel banner: [0.0] Linux version 6.18.51',text)
        self.assertIn('First kernel fault',text);self.assertIn('RIP: bpf_check',text)

    def test_probe_reports_verbose_ssh_and_worker_state(self):
        m,p=self.make()
        class Res:returncode=255;stdout='debug1: connect to address 127.0.0.1 port 23455: Connection refused\n'
        with mock.patch.object(r.subprocess,'run',return_value=Res()), mock.patch.object(r,'active',return_value=True):
            text=r.probe('vm1')
        self.assertIn('SSH probe exit=255',text);self.assertIn('Connection refused',text)

    def test_wait_ssh_reports_progress(self):
        m,p=self.make();seen=[]
        class Res:returncode=255;stdout='Connection reset by peer'
        with mock.patch.object(r.subprocess,'run',return_value=Res()), mock.patch.object(r.time,'sleep'):
            ok,last,n=r._wait_ssh_ready(m,0.001,progress=lambda a,l:seen.append((a,l)))
        self.assertFalse(ok)

    def test_boot_args_are_validated_and_applied(self):
        m,p=self.make()
        r.set_config('vm1',boot_args='systemd.unified_cgroup_hierarchy=0')
        self.assertIn('systemd.unified_cgroup_hierarchy=0',r.fc_config(r.load('vm1'))['boot-source']['boot_args'])
        for bad in ('root=/dev/sdb','init=/bin/sh','a;b','$(id)','x\ny'):
            with self.assertRaises(r.Error):r.set_config('vm1',boot_args=bad)
        r.set_config('vm1',boot_args='')
        self.assertNotIn('unified_cgroup',r.fc_config(r.load('vm1'))['boot-source']['boot_args'])

    def test_connection_refused_is_not_reported_as_nic_down(self):
        m,p=self.make()
        (p/'worker.log').write_text('relay: guest 172.16.0.2:22 unreachable: [Errno 111] Connection refused\n')
        (p/'console.log').write_text('[1.0] Linux version 6.1\n')
        with mock.patch.object(r,'active',return_value=True):
            text=r.diagnose('vm1')
        self.assertNotIn('guest NIC is not up',text);self.assertIn('nothing listens on 22',text)

    def test_bpf_oops_hint_lists_workarounds_and_detects_fault(self):
        m,p=self.make()
        (p/'console.log').write_text('BUG: kernel NULL pointer dereference\nWorkqueue: events bpf_prog_free_deferred\n')
        self.assertTrue(r._guest_oopsed('vm1'))
        with mock.patch.object(r,'active',return_value=True):
            text=r.diagnose('vm1')
        self.assertIn('--init /bin/sh',text);self.assertIn('--kernel K --rootfs R',text)

    def test_fsck_blocks_start_when_manual_repair_needed_and_ignores_clean(self):
        m,p=self.make();(p/'rootfs.ext4').write_bytes(b'fs')
        def result(rc):return mock.Mock(returncode=rc,stdout='out')
        with mock.patch.object(r.images,'disk_tool',return_value=result(0)) as tool:
            self.real_fsck('vm1');self.assertEqual(tool.call_args[0][:2],('e2fsck','-p'));tool.assert_called_once()
        # -p gives up, and so does -y: the start is refused, and the disk as it was is kept.
        with mock.patch.object(r.images,'disk_tool',return_value=result(4)):
            with self.assertRaisesRegex(r.Error,'could not repair rootfs.ext4'):self.real_fsck('vm1')
        kept=list(p.glob('rootfs.ext4.before-repair-*'))
        self.assertEqual([f.read_bytes() for f in kept],[b'fs'])

    def test_provisioning_failure_appends_guest_state_with_readonly_hint(self):
        m,p=self.make()
        calls=[]
        class R:
            def __init__(self,rc,out):self.returncode=rc;self.stdout=out
        def fake(cmd,**kw):
            calls.append(cmd)
            return R(2,'/bin/sh: 3: cannot create /etc/resolv.conf: Read-only file system') if len(calls)==1 \
                else R(0,'/dev/vda / ext4 ro,relatime 0 0\n--- dmesg (fs) ---\nEXT4-fs error')
        with mock.patch.object(r.subprocess,'run',side_effect=fake):
            with self.assertRaises(r.Error) as ctx:r._ssh_script(m,'true')
        self.assertIn('Read-only file system',str(ctx.exception));self.assertIn('HINT: the guest root filesystem is read-only',str(ctx.exception))

    def test_readonly_hint_only_when_root_really_is_read_only(self):
        m,p=self.make()
        def report(probe_out):
            with mock.patch.object(r.subprocess,'run',return_value=mock.Mock(returncode=0,stdout=probe_out)):
                return r._guest_fs_report(m)
        healthy='/dev/root / ext4 rw,relatime,errors=remount-ro 0 0\n--- dmesg (fs) ---\nEXT4-fs (vda): mounted filesystem'
        self.assertNotIn('HINT',report(healthy))          # errors=remount-ro is a policy, not the state
        self.assertIn('HINT',report(healthy+'\nEXT4-fs (vda): Remounting filesystem read-only'))
        self.assertIn('HINT',report('/dev/root / ext4 ro,relatime 0 0\n--- dmesg (fs) ---'))

    def test_desktop_provisioning_repairs_interrupted_dpkg_first(self):
        m,p=self.make();m['profile']='desktop';m['desktop_ready']=False
        seen={}
        with mock.patch.object(r,'_ssh_script',side_effect=lambda mm,script,timeout=0:seen.setdefault('s',script)):
            r._provision_desktop(m)
        sc=seen['s']
        self.assertLess(sc.index('dpkg --configure -a'),sc.index('apt-get update'))
        self.assertLess(sc.index('apt-get update'),sc.index('apt-get install'))
        self.assertIn('useradd -m -s /bin/bash -U alice',sc);self.assertNotIn('-u 1000',sc)  # Ubuntu rootfs already owns UID 1000

    def test_vnc_unit_can_write_tmp_and_home_and_old_desktops_are_refreshed(self):
        from fcmgr import guest
        self.assertNotIn('-rendernode',guest.vnc_script())  # Ubuntu 24.04 Xtigervnc 1.13 rejects it
        self.assertNotIn('ProtectSystem=strict',guest.vnc_unit())  # strict makes /tmp and /home read-only
        m,p=self.make();m['profile']='desktop';m['desktop_ready']=True;m['desktop_rev']=1;r.save(m)
        seen={}
        with mock.patch.object(r,'_ssh_script',side_effect=lambda mm,script,timeout=0:seen.setdefault('s',script)):
            r._refresh_desktop(m)
        self.assertIn('systemctl restart fcmgr-vnc.service',seen['s']);self.assertEqual(r.load('vm1')['desktop_rev'],r._desktop_rev(r.load('vm1')))

    def test_analyze_serial_classifies_boots(self):
        self.assertEqual(r._analyze_serial('x\nBUG: unable to handle page fault\ny')[0],'FAIL')
        self.assertEqual(r._analyze_serial('boot\nubuntu-fc-uvm login: ')[0],'PASS')
        self.assertEqual(r._analyze_serial('[1.0] still booting')[0],'INCONCLUSIVE')

    def test_corruption_hint_fires_even_when_oops_header_is_outside_tail(self):
        m,p=self.make()
        (p/'console.log').write_text('[3.8] BUG: unable to handle page fault\n[3.8] Oops: 0010 [#1] SMP\n[3.8] RIP: 0010:0x106761\n'+'[3.9] trace\n'*60+'[4.0] Kernel panic - not syncing: Fatal exception in interrupt\n')
        with mock.patch.object(r,'active',return_value=True):
            text=r.diagnose('vm1')
        self.assertIn('Guest KERNEL oops',text);self.assertIn('fcmgr selftest',text)
        self.assertNotIn('mismatch or corrupt',text)

    def test_oops_suppresses_misleading_network_hints(self):
        m,p=self.make()
        (p/'console.log').write_text('BUG: kernel NULL pointer dereference\nOops: 0000 [#1]\n')
        (p/'worker.log').write_text('relay: guest 172.16.0.2:22 unreachable: [Errno 113] No route to host\n')
        with mock.patch.object(r,'active',return_value=True):
            text=r.diagnose('vm1')
        self.assertNotIn('NIC is not up',text)

    def test_selftest_uses_readonly_disk_and_no_network(self):
        m,p=self.make();(p/'rootfs.ext4').write_bytes(b'fs');seen={}
        class Proc:
            def __init__(self,cmd,**kw):
                cfg=json.loads(Path(cmd[cmd.index('--config-file')+1]).read_text());seen.update(cfg)
                kw['stdout'].write(b'[1.0] ubuntu login: \n')
            def poll(self):return None
            def terminate(self):pass
            def wait(self,timeout=None):return 0
        with mock.patch.object(r.os,'access',return_value=True), mock.patch.object(r.subprocess,'Popen',side_effect=Proc), \
             mock.patch.object(r,'_fc_bin',return_value='/bin/true'), mock.patch.object(r.time,'sleep'), \
             mock.patch.object(r,'active',return_value=False):
            text=r.selftest('vm1',seconds=10)
        self.assertTrue(seen['drives'][0]['is_read_only']);self.assertNotIn('network-interfaces',seen)
        self.assertIn('SELFTEST PASS',text)

    def test_selftest_bisect_options(self):
        m,p=self.make();seen={}
        k=Path(self.data)/'kx';k.write_bytes(b'k');f=Path(self.data)/'rx';f.write_bytes(b'f')
        class Proc:
            def __init__(self,cmd,**kw):
                seen.update(json.loads(Path(cmd[cmd.index('--config-file')+1]).read_text()))
            def poll(self):return None
            def terminate(self):pass
            def wait(self,timeout=None):return 0
        with mock.patch.object(r.os,'access',return_value=True), mock.patch.object(r.subprocess,'Popen',side_effect=Proc), mock.patch.object(r,'_fc_bin',return_value='/bin/true'), \
             mock.patch.object(r.time,'sleep'), mock.patch.object(r,'active',return_value=False):
            text=r.selftest('vm1',seconds=10,kernel_path=str(k),rootfs_path=str(f),init='/bin/sh')
        self.assertEqual(seen['drives'][0]['path_on_host'],str(f));self.assertEqual(seen['boot-source']['kernel_image_path'],str(k))
        self.assertIn('init=/bin/sh',seen['boot-source']['boot_args']);self.assertIn('SELFTEST PASS',text)
        with mock.patch.object(r.os,'access',return_value=True):
            with self.assertRaises(r.Error):r.selftest('vm1',init='sh;reboot',kernel_path=str(k),rootfs_path=str(f))
            with self.assertRaises(r.Error):r.selftest('vm1',rootfs_path='/nonexistent/x')

    def test_nested_host_gets_pcid_args_in_vm_config_and_selftest(self):
        m,p=self.make()
        with mock.patch.object(r,'detect_hypervisor',return_value='VirtualBox'):
            self.assertIn('nopcid noinvpcid',r.fc_config(m)['boot-source']['boot_args'])
            m['boot_extra']='nopcid';b=r.fc_config(m)['boot-source']['boot_args']
            self.assertEqual(b.split().count('nopcid'),1);self.assertIn('noinvpcid',b)
            with mock.patch.dict(os.environ,{'FCMGR_NO_NESTED_ARGS':'1'}):self.assertNotIn('noinvpcid',r.fc_config(m)['boot-source']['boot_args'])
        self.assertNotIn('nopcid',r.fc_config(self.make('vm2')[0])['boot-source']['boot_args'])  # bare metal: unchanged

    def test_hints_need_a_real_error(self):
        boot='[    0.4] tun: Universal TUN/TAP device driver, 1.6\nReached target multi-user.target - Multi-User System.\n'
        early='relay: guest 172.16.0.2:22 unreachable: [Errno 111] Connection refused\n'
        self.assertEqual(r._serial_hints(boot,'slirp4netns started\n'),[])
        self.assertIn('nothing listens on 22',' '.join(r._serial_hints(boot,early)))
        no_route='relay: guest 172.16.0.2:22 unreachable: [Errno 113] No route to host\n'
        only=r._serial_hints(boot,no_route+early)                        # the last word counts
        self.assertEqual(['nothing listens on 22' in h for h in only],[True])
        self.assertIn('cannot reach',' '.join(r._serial_hints(boot,early+no_route)))
        failed='Could not create the network device: Open tap device failed: Operation not permitted (os error 1)'
        self.assertIn('could not attach TAP',' '.join(r._serial_hints(boot+failed,'')))

    def test_a_working_connection_gets_no_hints_and_no_failure_report(self):
        with tempfile.TemporaryDirectory() as td,mock.patch.object(r,'DATA',Path(td)):
            p=Path(td)/'vms/vm1';p.mkdir(parents=True)
            (p/'worker.log').write_text('relay: guest 172.16.0.2:22 unreachable: [Errno 111] Connection refused\n')
            (p/'console.log').write_text('login:\n')
            text=r.diagnose('vm1','debug1: ok',headline='SSH probe exit=0',works=True)
            self.assertNotIn('HINT',text);self.assertIn('Nothing is wrong',text)
            self.assertFalse((p/'last-failure.txt').exists())
            self.assertIn('HINT',r.diagnose('vm1','refused'));self.assertTrue((p/'last-failure.txt').exists())

    def test_ssh_does_not_take_the_language_along(self):
        with mock.patch.dict(r.os.environ,{'LANG':'it_IT.UTF-8','LC_TIME':'it_IT.UTF-8','LANGUAGE':'it','KEEP':'1'}):
            env=r.ssh_env(PATH='/bin')
        self.assertEqual({k:v for k,v in env.items() if k in ('KEEP','PATH','LANGUAGE') or k.startswith(('LC_','LANG'))},
                         {'KEEP':'1','PATH':'/bin','LC_CTYPE':'C.UTF-8'})

    def test_userns_problem_reports_stderr_and_sysctls(self):
        class R:returncode=1;stderr='unshare: unshare failed: Operation not permitted'
        with mock.patch.object(r,'_which',return_value='/usr/bin/unshare'), mock.patch.object(r.subprocess,'run',return_value=R()):
            why=r.userns_problem()
        self.assertIn('Operation not permitted',why);self.assertIn('apparmor_restrict_unprivileged_userns',why)
        class OK:returncode=0;stderr=''
        with mock.patch.object(r,'_which',return_value='/usr/bin/unshare'), mock.patch.object(r.subprocess,'run',return_value=OK()):
            self.assertIsNone(r.userns_problem())

    def test_virtualbox_is_detected_and_warned(self):
        def fake_read(self_,*a,**k):
            return {'product_name':'VirtualBox','sys_vendor':'innotek GmbH','board_vendor':'Oracle Corporation'}.get(self_.name,'')
        with mock.patch.object(Path,'read_text',fake_read):
            self.assertEqual(self.real_detect(),'VirtualBox')
            with mock.patch.object(r,'detect_hypervisor',self.real_detect):w=self.real_virt_warning()
        self.assertIn('VirtualBox',w);self.assertIn('#751',w);self.assertIn('not a verdict',w)

    def test_bare_metal_has_no_warning(self):
        with mock.patch.object(Path,'read_text',return_value=''), mock.patch.object(r.shutil,'which',return_value=None):
            self.assertIsNone(self.real_detect())
            with mock.patch.object(r,'detect_hypervisor',self.real_detect):self.assertIsNone(self.real_virt_warning())

    def test_ctrl_alt_del_hits_firecracker_actions_api(self):
        m,p=self.make()
        sockpath=Path(tempfile.mkdtemp(prefix='fcs-'))/'a.sock'
        got={}
        srv=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);srv.bind(str(sockpath));srv.listen(1)
        def serve():
            c,_=srv.accept();got['req']=c.recv(4096);c.sendall(b'HTTP/1.1 204 No Content\r\n\r\n');c.close()
        th=threading.Thread(target=serve);th.start()
        with mock.patch.object(r,'vm_path',return_value=sockpath.parent):
            (sockpath.parent/'api.sock').symlink_to(sockpath)
            ok=r._send_ctrl_alt_del('vm1')
        th.join();srv.close()
        self.assertTrue(ok);self.assertIn(b'PUT /actions',got['req']);self.assertIn(b'SendCtrlAltDel',got['req'])

    def test_stop_prefers_clean_shutdown_then_falls_back(self):
        m,p=self.make()
        state={'n':0}
        def act(name):
            state['n']+=1;return state['n']<3   # alive for the first two probes
        with mock.patch.object(r,'worker_pid',return_value=4242), mock.patch.object(r.os,'getpgid',return_value=4242), \
             mock.patch.object(r,'active',side_effect=act), mock.patch.object(r,'_send_ctrl_alt_del',return_value=True) as cad, \
             mock.patch.object(r.os,'killpg') as kp, mock.patch.object(r.time,'sleep'):
            r.stop('vm1')
        cad.assert_called_once();kp.assert_not_called()
        with mock.patch.object(r,'worker_pid',return_value=4242), mock.patch.object(r.os,'getpgid',return_value=4242), \
             mock.patch.object(r,'active',side_effect=[True]*153+[False]), mock.patch.object(r,'_send_ctrl_alt_del',return_value=True), \
             mock.patch.object(r,'_reap_orphans'), mock.patch.object(r.os,'killpg') as kp, mock.patch.object(r.time,'sleep'):
            r.stop('vm1')
        kp.assert_called_once_with(4242,r.signal.SIGTERM)
        # A worker that ignores SIGTERM is killed.
        with mock.patch.object(r,'worker_pid',return_value=4242), mock.patch.object(r.os,'getpgid',return_value=4242), \
             mock.patch.object(r,'active',side_effect=[True]*204+[False]), mock.patch.object(r,'_send_ctrl_alt_del',return_value=True), \
             mock.patch.object(r,'_reap_orphans'), mock.patch.object(r.os,'killpg') as kp, mock.patch.object(r.time,'sleep'):
            r.stop('vm1')
        self.assertEqual([x[0][1] for x in kp.call_args_list],[r.signal.SIGTERM,r.signal.SIGKILL])

    def test_provisioning_retries_then_succeeds_but_not_when_guest_died(self):
        m,p=self.make();m['profile']='desktop';m['desktop_ready']=False
        calls=[]
        def flaky(mm,script,timeout=0):
            calls.append(1)
            if len(calls)<3:raise r.Error('Guest provisioning failed:\nSegmentation fault')
        with mock.patch.object(r,'_ssh_script',side_effect=flaky), mock.patch.object(r,'active',return_value=True), \
             mock.patch.object(r,'_guest_oopsed',return_value=False), mock.patch.object(r,'_wait_ssh_ready',return_value=(True,'',1)):
            r._provision_desktop(m)
        self.assertEqual(len(calls),3);self.assertTrue(r.load('vm1').get('desktop_ready') or m['desktop_ready'])
        with mock.patch.object(r,'_ssh_script',side_effect=r.Error('x')) as s2, mock.patch.object(r,'active',return_value=True), \
             mock.patch.object(r,'_guest_oopsed',return_value=True):
            with self.assertRaises(r.Error):r._provision_desktop({**m,'desktop_ready':False})
        self.assertEqual(s2.call_count,1)

    def test_ssh_script_timeout_becomes_manager_error(self):
        m,p=self.make()
        with mock.patch.object(r.subprocess,'run',side_effect=r.subprocess.TimeoutExpired('ssh',1)):
            with self.assertRaisesRegex(r.Error,'timed out'):r._ssh_script(m,'true',timeout=1)

    def test_native_payload_does_not_install_legacy_root_daemon_units(self):
        text=(Path(__file__).resolve().parents[1]/'packaging'/'build_native.py').read_text()
        self.assertNotIn("usr/lib/systemd/system/fcmgr.socket",text)
        self.assertNotIn("usr/lib/systemd/system/fcmgr.service",text)
        self.assertNotIn("usr/lib/systemd/system/fcmgr@.service",text)

if __name__=='__main__':unittest.main()
