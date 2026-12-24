"""TUI behavior tests without a real terminal or KVM host."""
import curses
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from fcmgr import tui, rootless


class FakeWindow:
    def __init__(self, keys=(), width=120, height=36):
        self.keys=list(keys)
        self.w=width
        self.h=height
        self.drawn=[]

    def getmaxyx(self):return (self.h,self.w)
    def erase(self):pass
    def clear(self):pass
    def refresh(self):pass
    def addnstr(self,y,x,s,n,attr=0):self.drawn.append((y,x,s[:n]))
    def getch(self):return self.keys.pop(0) if self.keys else 27
    def keypad(self,value):pass
    def timeout(self,value):pass


class TuiTests(unittest.TestCase):
    def setUp(self):
        self.td=tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        patch=mock.patch.object(rootless,'DATA',Path(self.td.name))
        patch.start();self.addCleanup(patch.stop)

    def test_manager_uses_current_source_not_path_launcher(self):
        cmd=tui.cli_command('setup')
        self.assertEqual(cmd[0],os.sys.executable)
        self.assertTrue(cmd[1].endswith('/fcmgr.py'))
        self.assertEqual(cmd[-1],'setup')

    def test_primary_mouse_click_and_wheel(self):
        self.assertTrue(tui.mouse_primary(curses.BUTTON1_CLICKED))
        self.assertTrue(tui.mouse_primary(curses.BUTTON1_RELEASED))
        self.assertFalse(tui.mouse_primary(curses.BUTTON1_PRESSED))
        self.assertEqual(tui.mouse_wheel(curses.BUTTON4_PRESSED),-1)
        self.assertEqual(tui.mouse_wheel(curses.BUTTON5_PRESSED),1)

    def test_clickable_ui_buttons_render(self):
        w=FakeWindow()
        u=tui.UI(w)
        u.paint()
        self.assertEqual(u.hit(3,4),'vms')
        self.assertIn('new',[x[-1] for x in u.hits])
        self.assertEqual(u.hit(3,35),'setup')
        self.assertIn('◆  FIRECRACKER MANAGER',''.join(x[2] for x in w.drawn))

    def test_clickable_vm_rows_select_without_executing(self):
        w=FakeWindow()
        with mock.patch.object(tui.backend,'names',return_value=['vm1','vm2']), \
             mock.patch.object(tui.backend,'status',side_effect=lambda n: {
                 'name':n,'status':'stopped','vcpu':2,'memory':2048,'network':'nat',
                 'profile':'base','disk':4,'suite':'trixie','ip':None}):
            u=tui.UI(w)
            u.paint()
            self.assertEqual(u.hit(8,5),('select',0))
            self.assertEqual(u.hit(9,5),('select',1))
            u.action(u.hit(9,5))
            self.assertEqual(u.selection,1)

    def test_modal_all_fields_reachable_in_20_row_terminal(self):
        w=FakeWindow([9]*7+[10],height=20,width=80)
        u=tui.UI(w)
        with mock.patch.object(u,'paint',return_value=None):
            fields=[(str(i),f'field {i}','test',None) for i in range(7)]
            result=u.modal('Test',fields)
        self.assertEqual(len(result),7)
        self.assertTrue(any('field 6' in x[2] for x in w.drawn))

    def test_failed_creation_keeps_activity_log_visible(self):
        w = FakeWindow()
        u = tui.UI(w)
        def failed_create():
            u.page = 'activity'
        with mock.patch.object(u,'new_vm',side_effect=failed_create):
            u.action('new')
        self.assertEqual(u.page,'activity')

    def test_successful_creation_returns_to_instances(self):
        w = FakeWindow()
        u = tui.UI(w)
        u.page = 'setup'
        with mock.patch.object(u,'new_vm',return_value=None):
            u.action('new')
        self.assertEqual(u.page,'vms')

    def test_modal_cancel_does_not_submit(self):
        w=FakeWindow([27])
        u=tui.UI(w)
        with mock.patch.object(u,'paint',return_value=None):
            result=u.modal('test',[('v','Value','hi',None)])
        self.assertIsNone(result)

    def test_footer_key_hints_are_clickable(self):
        w=FakeWindow()
        u=tui.UI(w)
        u.paint()
        targets=[x[-1] for x in u.hits if x[1]==w.h-1]
        for action in ('new','setup','activity','help','quit','next'):
            self.assertIn(action,targets)

    def test_modal_choice_click_cycles_both_directions(self):
        w=FakeWindow(width=120,height=36)
        u=tui.UI(w)
        clicks=[]
        def getmouse():
            return clicks.pop(0)
        fields=[('os','Guest OS','b',['a','b','c'])]
        with mock.patch.object(u,'paint',return_value=None), \
             mock.patch.object(tui.curses,'getmouse',side_effect=getmouse):
            # Find the field geometry from a first render, then click it.
            w.keys=[27]
            u.modal('T',fields)
            row=[d for d in w.drawn if '‹ b ›' in d[2]][0]
            fy,fx=row[0],row[1]
            clicks[:]=[(0,fx+10,fy,0,curses.BUTTON1_CLICKED),(0,fx+1,fy,0,curses.BUTTON1_CLICKED),
                       (0,fx+1,fy,0,curses.BUTTON1_CLICKED)]
            w.keys=[curses.KEY_MOUSE]*3+[9,10]
            result=u.modal('T',fields)
        self.assertEqual(result['os'],'a')   # b -> c -> b -> a

    def test_modal_shows_hint_from_label_parentheses(self):
        self.assertEqual(tui.split_label('Disk location (blank = local)'),('Disk location','blank = local'))
        self.assertEqual(tui.split_label('vCPU'),('vCPU',''))

    def test_incomplete_vm_offers_retry_and_running_vm_offers_stop(self):
        w=FakeWindow()
        statuses={'a':'running','b':'incomplete'}
        with mock.patch.object(tui.backend,'names',return_value=['a','b']), \
             mock.patch.object(tui.backend,'status',side_effect=lambda n: {
                 'name':n,'status':statuses[n],'vcpu':2,'memory':2048,'network':'nat',
                 'profile':'base','disk':4,'suite':'trixie','ip':None}):
            u=tui.UI(w)
            u.paint()
            acts=[x[-1] for x in u.hits if x[1]<w.h-1]
            self.assertIn('toggle',acts);self.assertNotIn('retry',acts)
            self.assertIn('↵ Stop',''.join(x[2] for x in w.drawn))
            u.selection=1;u.paint()
            acts=[x[-1] for x in u.hits if x[1]<w.h-1]
            self.assertIn('retry',acts);self.assertNotIn('toggle',acts)

    def test_small_terminal_renders_resize_hint(self):
        w=FakeWindow(width=60,height=15)
        u=tui.UI(w)
        u.paint()
        self.assertIn('Terminal too small',''.join(x[2] for x in w.drawn))

    def test_log_highlighting_tokens(self):
        line='W: missing /lib/fw.bin at https://x.org key=val 12 MiB "q" 127.0.0.1:22'
        parts=tui.highlight(line)
        self.assertEqual(''.join(t for t,_ in parts),line)
        tokens=[t for t,_ in parts]
        for tok in ('W:','/lib/fw.bin','https://x.org','key','12 MiB','"q"','127.0.0.1:22'):
            self.assertIn(tok,tokens)


class RootlessSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        vals=(('DATA',Path(self.tmp.name)),
              ('BIN',Path(self.tmp.name)/'bin'/'firecracker'),
              ('KERNELS',Path(self.tmp.name)/'kernels'),
              ('IMAGES',Path(self.tmp.name)/'images'))
        for name,val in vals:
            patch=mock.patch.object(rootless,name,val)
            patch.start();self.addCleanup(patch.stop)

    def test_setup_installs_all_downloadable_resources_then_is_idempotent(self):
        def fake_binary(*args,**kwargs):
            rootless.BIN.parent.mkdir(parents=True,exist_ok=True);rootless.BIN.write_bytes(b'binary')
        def fake_kernel(*args,**kwargs):
            rootless.KERNELS.mkdir(parents=True,exist_ok=True)
            p=rootless.KERNELS/'vmlinux-1.2.3-ci-v1.0';p.write_bytes(b'kernel');return p
        def fake_rootfs(*args,**kwargs):
            rootless.IMAGES.mkdir(parents=True,exist_ok=True)
            p=rootless.IMAGES/'ubuntu-24.04-ci-v1.0.squashfs';p.write_bytes(b'x'*1024);return p
        with mock.patch.object(rootless,'install_firecracker',side_effect=fake_binary) as install, \
             mock.patch.object(rootless,'fetch_kernel',side_effect=fake_kernel) as fetch, \
             mock.patch.object(rootless,'fetch_ci_rootfs',side_effect=fake_rootfs) as image:
            rootless.setup_runtime();rootless.setup_runtime()
        install.assert_called_once();fetch.assert_called_once();image.assert_called_once()

    def test_rootless_create_autoprovisions_resources(self):
        kernel=Path(self.tmp.name)/'kernels'/'vmlinux-6.1.155-ci-v1.15';kernel.parent.mkdir(parents=True);kernel.write_bytes(b'k')
        image=Path(self.tmp.name)/'images'/'ubuntu-24.04-ci-v1.15.squashfs';image.parent.mkdir(parents=True);image.write_bytes(b'i')
        def fake_run(*args,**kwargs):
            if '-f' in args:
                target=Path(args[args.index('-f')+1]);target.write_text('key');Path(str(target)+'.pub').write_text('pub')
            return mock.Mock(returncode=0,stdout='')
        def fake_build(cmd,name):
            Path(cmd[-3]).write_bytes(b'0'*1024*1024)
            # the conversion script generates the guest host key inside the tree
            tree=Path(cmd[-5]);(tree/'etc/ssh').mkdir(parents=True)
            (tree/'etc/ssh/ssh_host_ed25519_key.pub').write_text('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHostKeyForTest \n')
        with mock.patch.object(rootless,'runtime_state',return_value={'Firecracker':False,'Guest kernel':False,'Known-good CI rootfs':False}), \
             mock.patch.object(rootless,'setup_runtime') as setup, \
             mock.patch.object(rootless,'_find_kernel',return_value=kernel), \
             mock.patch.object(rootless,'_find_ci_rootfs',return_value=image), \
             mock.patch.object(rootless,'_port_for',return_value=23891), \
             mock.patch.object(rootless,'run',side_effect=fake_run), \
             mock.patch.object(rootless,'_build_guest_image',side_effect=fake_build), \
             mock.patch.object(rootless.subprocess,'run',return_value=mock.Mock(returncode=0,stdout='')):
            rootless.create('demo',network='none',os_='ubuntu-24.04')
            setup.assert_called_once()
        self.assertTrue((rootless.vm_path('demo')/'rootfs.ext4').is_file())
        # the host key fcmgr generated is pinned, so even the first SSH connection is verified
        m=rootless.load('demo')
        self.assertTrue(m['host_key_pinned'])
        self.assertEqual((rootless.vm_path('demo')/'known_hosts').read_text(),
                         'fcmgr-demo ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHostKeyForTest\n')
        m['network']='nat';cmd=rootless._ssh_cmd(m)
        self.assertIn('StrictHostKeyChecking=yes',cmd);self.assertIn('HostKeyAlias=fcmgr-demo',cmd)
        self.assertNotIn('StrictHostKeyChecking=accept-new',cmd)

    def test_create_complete_existing_vm_never_downloads(self):
        rootless.layout();p=rootless.vm_path('demo');p.mkdir()
        rootless.save({'rootless':True,'name':'demo','profile':'base','vcpu':1,'memory':1024,
                       'disk':4,'network':'none','suite':'ubuntu-ci','kernel':'x','ssh_port':2222,
                       'extra_disks':[],'host_access':'deny','uplink':None})
        with mock.patch.object(rootless,'setup_runtime') as setup:
            with self.assertRaisesRegex(rootless.Error,'already exists'):
                rootless.create('demo',network='none',os_='ubuntu-24.04')
            setup.assert_not_called()


if __name__=='__main__':unittest.main()
