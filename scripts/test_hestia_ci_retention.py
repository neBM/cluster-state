#!/usr/bin/env python3
"""CI host-storage retention and uv-cache filesystem-safety tests."""
import errno
from _ci_testkit import *  # noqa: F401,F403


class RetentionFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='retention-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.builds, self.cache = self.base / 'builds', self.base / 'cache'
        self.builds.mkdir()
        self.cache.mkdir()
        self.roots = ((self.builds, 7), (self.cache, 30))
        self.now = 2_000_000_000

    def candidate(self, root, name, age):
        path = root / name
        (path / 'nested').mkdir(parents=True)
        file = path / 'nested/data'
        file.write_text(name)
        stamp = self.now - age * r.DAY
        os.utime(file, (stamp, stamp))
        return path

    def run_retention(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()) as output, \
                patch.object(r, 'WORKSPACE_ROOT', self.builds), \
                patch.object(r, 'UV_ROOT', self.cache / 'uv'), \
                patch.object(r, 'ROOTS', self.roots):
            r.retain(self.roots, now=self.now, used=kwargs.pop('used', lambda _: 50),
                     available=kwargs.pop('available', lambda _: r.COLD_RESERVE),
                     opened=kwargs.pop('opened', set), mounts=kwargs.pop('mounts', set),
                     **kwargs)
        return output.getvalue()

class RetentionTests(RetentionFixture):
    def test_no_tool_namespace_pinned_go_dirs_reclaimable_by_age(self):
        # The reclaimer pins nothing: every cache dir — including the Go GOPATH
        # that holds installed tools — is reclaimable by age, and jobs rebuild
        # what they need (CI `command -v <tool> || go install ...`, version-scoped
        # GOPATH). Always-required tools belong in the build image, not here.
        tool = self.candidate(self.cache, 'go-go1.26.11', 40)
        build = self.candidate(self.cache, 'go-build-go1.26.11', 40)
        mod = self.candidate(self.cache, 'gomod', 40)
        self.run_retention(execute=True, used=lambda _: 50)
        self.assertFalse(tool.exists(), 'go-go GOPATH is a reclaimable cache')
        self.assertFalse(build.exists(), 'go build cache is reclaimable')
        self.assertFalse(mod.exists(), 'go module cache is reclaimable')

    def test_age_uses_newest_descendant_file_not_directory(self):
        stale = self.candidate(self.builds, 'stale', 8)
        fresh = self.candidate(self.cache, 'fresh', 40)
        new = fresh / 'nested/new'
        new.write_text('new')
        os.utime(new, (self.now, self.now))
        for path in (fresh, fresh / 'nested'):
            os.utime(path, (1, 1))
        self.run_retention(execute=True)
        self.assertFalse(stale.exists())  # Newly touched parent does not save old files.
        self.assertTrue(fresh.exists())   # Old parent does not expire a fresh descendant.
        self.assertTrue(self.builds.is_dir())
        self.assertTrue(self.cache.is_dir())

    def test_cache_30_day_boundary(self):
        old = self.candidate(self.cache, 'old', 30)
        fresh = self.candidate(self.cache, 'fresh', 29)
        owner = self.cache.stat().st_uid, self.cache.stat().st_gid
        self.run_retention(execute=True)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(owner, (self.cache.stat().st_uid, self.cache.stat().st_gid))

    def test_pressure_workspace_then_oldest_cache_until_65(self):
        work = self.candidate(self.builds, 'workspace', 1)
        old = self.candidate(self.cache, 'old', 2)
        new = self.candidate(self.cache, 'new', 1)
        def used(_):
            return 65 + 5 * int(work.exists()) + 5 * int(old.exists())
        self.run_retention(execute=True, used=used)
        self.assertFalse(work.exists())
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_at_67_triggers_pressure_cleanup_to_65(self):
        path = self.candidate(self.builds, 'young', 1)
        self.run_retention(execute=True, used=lambda _: 65 + 2 * path.exists())
        self.assertFalse(path.exists())

    def test_under_67_preserves_young_data(self):
        path = self.candidate(self.builds, 'young', 1)
        self.run_retention(execute=True, used=lambda _: 66.99)
        self.assertTrue(path.exists())

    def test_age_cleanup_precedes_capacity_backstop(self):
        old = self.candidate(self.cache, 'aged', 40)
        young = self.candidate(self.builds, 'young', 1)
        self.run_retention(execute=True, used=lambda _: 66 + 10 * old.exists())
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())

    def test_dry_run_never_mutates(self):
        path = self.candidate(self.cache, 'old', 40)
        output = self.run_retention(execute=False, used=lambda _: 80)
        self.assertIn('WOULD DELETE', output)
        self.assertTrue(path.exists())

    def test_idle_workspace_unlinks_nested_symlink_only(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve outside data')
        before = sentinel.stat()
        path = self.candidate(self.builds, 'old-workspace', 8)
        link = path / 'nested/link'
        link.symlink_to(outside, target_is_directory=True)
        stamp = self.now - 8 * r.DAY
        os.utime(link, (stamp, stamp), follow_symlinks=False)
        self.run_retention(execute=True)
        self.assertFalse(path.exists())
        self.assertFalse(link.is_symlink())
        self.assertEqual(sentinel.read_text(), 'preserve outside data')
        self.assertEqual(sentinel.stat(), before)

    def test_workspace_link_forms_never_open_or_follow_targets(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve')
        target_before = sentinel.stat(), outside.stat()
        for form in ('absolute-file', 'relative-file', 'directory', 'dangling', 'cycle'):
            with self.subTest(form=form):
                path = self.candidate(self.builds, form, 8)
                link = path / 'nested/link'
                target = {'absolute-file': sentinel, 'relative-file': '../../../outside/sentinel',
                          'directory': outside, 'dangling': 'missing', 'cycle': 'link'}[form]
                link.symlink_to(target)
                stamp = self.now - 8 * r.DAY
                os.utime(link, (stamp, stamp), follow_symlinks=False)
                original_open, original_stat = r.os.open, r.os.stat
                def no_link_open(name, flags, *args, **kwargs):
                    self.assertNotEqual(str(name), 'link', 'symlink leaf was opened')
                    return original_open(name, flags, *args, **kwargs)
                def no_link_follow(name, *args, **kwargs):
                    if str(name) == 'link':
                        self.assertIs(kwargs.get('follow_symlinks'), False)
                    return original_stat(name, *args, **kwargs)
                with patch.object(r.os, 'open', no_link_open), \
                        patch.object(r.os, 'stat', no_link_follow):
                    self.run_retention(execute=True)
                self.assertFalse(path.exists())
                self.assertEqual((sentinel.stat(), outside.stat()), target_before)
        self.assertEqual(sentinel.read_text(), 'preserve')

    def test_workspace_link_own_freshness_and_default_helper_veto(self):
        path = self.candidate(self.builds, 'fresh-link', 8)
        link = path / 'nested/link'
        link.symlink_to('missing')
        os.utime(link, (self.now, self.now), follow_symlinks=False)
        self.run_retention(execute=True)
        self.assertTrue(link.is_symlink())
        device = path.stat().st_dev
        with self.assertRaises(r.Refuse):
            r.snapshot(path, device)
        generic = path / 'generic'
        generic.mkdir()
        (generic / 'link').symlink_to('missing')
        with self.assertRaises(r.Refuse):
            r.remove_tree(generic, device, set(), set(), r.identity(generic.stat()))
        (generic / 'link').unlink()
        generic.rmdir()
        # Symlink leaves are unlinked without following in either root.
        self.now = link.lstat().st_ctime + r.DAY
        old = self.now - 8 * r.DAY
        os.utime(path / 'nested/data', (old, old))
        os.utime(link, (old, old), follow_symlinks=False)
        _, latest = r.snapshot(path, device, links=True)
        self.assertEqual(latest, link.lstat().st_ctime)
        self.run_retention(execute=True)
        self.assertTrue(link.is_symlink())

    def test_root_and_candidate_links_stay_protected_and_cache_link_leaf_is_unlinked(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve')
        alias = self.base / 'root-alias'
        alias.symlink_to(self.builds, target_is_directory=True)
        with self.assertRaises(r.Refuse):
            r.retain(((alias, 7),), opened=set, mounts=set)
        candidate_alias = self.builds / 'alias'
        candidate_alias.symlink_to(outside, target_is_directory=True)
        for links in (False, True):
            with self.subTest(links=links), self.assertRaises(r.Refuse):
                r.snapshot(candidate_alias, self.builds.stat().st_dev, links=links)
            with self.subTest(links=links), self.assertRaises(r.Refuse):
                r.remove_tree(candidate_alias, self.builds.stat().st_dev, set(), set(),
                              r.identity(candidate_alias.lstat()), links=links)
        cached = self.candidate(self.cache, 'cache-link', 40)
        (cached / 'nested/link').symlink_to(outside)
        self.roots = ((self.cache, 7), (self.builds, 30))
        output = self.run_retention(execute=True)
        self.assertIn('PROTECTED', output)  # candidate alias remains protected
        self.assertFalse(cached.exists())
        self.assertTrue(candidate_alias.is_symlink())
        self.assertEqual(sentinel.read_text(), 'preserve')

    def test_workspace_link_changes_between_proofs_refuse(self):
        for change in ('retarget', 'replace-directory', 'replace-candidate'):
            with self.subTest(change=change):
                path = self.candidate(self.builds, change, 8)
                link = path / 'nested/link'
                link.symlink_to('missing')
                old = self.now - 8 * r.DAY
                os.utime(link, (old, old), follow_symlinks=False)
                def gate():
                    if change == 'replace-candidate':
                        path.rename(path.with_name('moved'))
                        path.mkdir()
                    elif change == 'replace-directory':
                        (path / 'nested').rename(path / 'saved')
                        (path / 'nested').symlink_to(self.base)
                    else:
                        link.unlink()
                        link.symlink_to('different-missing')
                        os.utime(link, (old, old), follow_symlinks=False)
                with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
                    self.run_retention(execute=True, gate=gate)
                self.assertTrue(path.is_dir())
                # Each race gets its own workspace pair; no prior residual is consumed.
                self.builds = self.base / (change + '-next-builds')
                self.cache = self.base / (change + '-next-cache')
                self.builds.mkdir()
                self.cache.mkdir()
                self.roots = ((self.builds, 7), (self.cache, 30))

    def test_workspace_link_safety_fences_and_rechecks(self):
        path = self.candidate(self.builds, 'guarded', 8)
        link = path / 'nested/link'
        link.symlink_to('missing')
        old = self.now - 8 * r.DAY
        os.utime(link, (old, old), follow_symlinks=False)
        link_id = r.identity(link.lstat())
        for evidence in ('opened', 'mounts'):
            for pass_number in (1, 2):
                with self.subTest(evidence=evidence, pass_number=pass_number):
                    calls = 0
                    def scan():
                        nonlocal calls
                        calls += 1
                        return {link_id} if calls >= pass_number else set()
                    if pass_number == 1:
                        output = self.run_retention(execute=True, **{evidence: scan})
                        self.assertIn('PROTECTED', output)
                    else:
                        with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
                            self.run_retention(execute=True, **{evidence: scan})
                    self.assertTrue(link.is_symlink())
        with self.assertRaises(r.Refuse):
            r.snapshot(path, path.stat().st_dev ^ 1, links=True)
        original_stat = r.os.stat
        def other_device(name, *args, **kwargs):
            st = original_stat(name, *args, **kwargs)
            if str(name) == 'link':
                return SimpleNamespace(st_dev=st.st_dev ^ 1, st_ino=st.st_ino,
                                       st_mode=st.st_mode)
            return st
        with patch.object(r.os, 'stat', other_device):
            self.assertIn('PROTECTED', self.run_retention(execute=True))
        self.assertTrue(link.is_symlink())
        def denied_gate():
            raise r.Refuse('fixture API refusal')
        with self.assertRaisesRegex(r.Refuse, 'API refusal'):
            self.run_retention(execute=True, gate=denied_gate)
        self.assertTrue((path / 'nested/data').is_file())
        special = path / 'nested/special'
        os.mkfifo(special)
        self.assertIn('PROTECTED', self.run_retention(execute=True))
        self.assertTrue(link.is_symlink())
        with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
            self.run_retention(execute=True, used=lambda _: 80)

    def test_workspace_link_and_directory_replacement_during_deletion_refuse(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve')
        for race in ('link', 'directory'):
            with self.subTest(race=race):
                path = self.candidate(self.builds, race + '-workspace', 8)
                link = path / 'nested/link'
                link.symlink_to(outside)
                proof, _ = r.snapshot(path, path.stat().st_dev, links=True)
                original = r.os.stat
                changed = False
                def metadata(name, *args, **kwargs):
                    nonlocal changed
                    st = original(name, *args, **kwargs)
                    if not changed and str(name) == ('link' if race == 'link' else 'nested'):
                        changed = True
                        if race == 'link':
                            link.unlink()
                            link.symlink_to('different-missing')
                        else:
                            (path / 'nested').rename(path / 'saved')
                            (path / 'nested').symlink_to(outside)
                    return st
                with patch.object(r.os, 'stat', metadata), self.assertRaises((r.Refuse, OSError)):
                    r.remove_tree(path, path.stat().st_dev, set(), set(), proof[1], links=True)
                self.assertTrue(changed)
                self.assertTrue(path.exists())
                self.assertEqual(sentinel.read_text(), 'preserve')

    def test_cache_symlink_leaves_unlinked_without_following_and_store_names_reclaimed(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve')
        target = self.candidate(self.cache, 'unsafe', 40)
        (target / 'link').symlink_to(outside, target_is_directory=True)
        (self.cache / 'alias').symlink_to(outside, target_is_directory=True)
        store = self.candidate(self.cache, 'storage', 40)
        safe = self.candidate(self.cache, 'safe', 40)
        output = self.run_retention(execute=True)
        self.assertIn('PROTECTED', output)
        self.assertEqual(sentinel.read_text(), 'preserve')
        self.assertFalse(target.exists())
        self.assertTrue((self.cache / 'alias').is_symlink())
        self.assertFalse(store.exists())
        self.assertFalse(safe.exists())

    def test_cross_device_and_same_device_mount_rejected(self):
        path = self.candidate(self.cache, 'mounted', 40)
        with self.assertRaises(r.Refuse):
            r.snapshot(path, path.stat().st_dev + 1)
        self.run_retention(execute=True, mounts=lambda: {r.identity((path / 'nested').stat())})
        self.assertTrue(path.exists())

    def test_open_file_path_alias_and_cwd_inode_protection(self):
        path = self.candidate(self.cache, 'busy', 40)
        alias = self.base / 'different-path'
        os.link(path / 'nested/data', alias)
        proc = self.base / 'proc'
        proc.mkdir()
        (proc / str(os.getpid())).symlink_to('/proc/self', target_is_directory=True)
        with alias.open():
            self.run_retention(execute=True, opened=lambda: r.open_ids(proc))
        self.assertTrue(path.exists())
        previous = Path.cwd()
        try:
            os.chdir(path / 'nested')
            self.assertIn(r.identity(Path.cwd().stat()), r.open_ids(proc))
        finally:
            os.chdir(previous)

    def fd_owner(self, pid='21610', targets=()):
        proc = self.base / 'proc'
        owner = proc / pid
        fd = owner / 'fd'
        fd.mkdir(parents=True, exist_ok=True)
        (owner / 'cwd').mkdir(exist_ok=True)
        references = []
        for name, target in targets:
            reference = fd / name
            reference.symlink_to(target)
            references.append(reference)
        return proc, references

    def test_transient_fd_permission_error_retries_then_succeeds(self):
        # A live process (e.g. qbittorrent-nox) churns its fd table: one fd
        # readlink transiently EACCES even for a root reader. One retry resolves.
        path = self.candidate(self.cache, 'busy', 40)
        opened_file = path / 'nested/data'
        proc, references = self.fd_owner(targets=[('25', opened_file)])
        reference = references[0]
        original = Path.stat
        calls = []
        def flaky(p, *args, **kwargs):
            if p == reference:
                calls.append(p)
                if len(calls) == 1:
                    raise PermissionError('transient fd churn')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', flaky), patch.object(r.time, "sleep", lambda _seconds: None):
            ids = r.open_ids(proc)
        self.assertEqual(calls, [reference, reference])
        self.assertIn(r.identity(opened_file.stat()), ids)

    def test_persistent_fd_permission_error_still_aborts(self):
        # Preserve the safety fence: an fd still unreadable after all bounded
        # retries must still abort the whole scan (an incomplete scan is unsafe).
        proc, references = self.fd_owner(targets=[('25', self.cache / 'plain')])
        (self.cache / 'plain').write_text('x')
        reference = references[0]
        original = Path.stat
        def denied(p, *args, **kwargs):
            if p == reference:
                raise PermissionError('persistent fd churn')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', denied), patch.object(r.time, "sleep", lambda _seconds: None):
            with self.assertRaises(PermissionError):
                r.open_ids(proc)

    def test_persistent_fd_eacces_outside_roots_is_skipped(self):
        # A fd whose stat() persistently EACCES but whose readlink target is
        # provably outside every cleanup root cannot be a cache file (e.g. a
        # torrent client's /data fd). The scan must skip it, not abort.
        outside = self.base / 'data' / 'deleted.mkv'
        proc, references = self.fd_owner(targets=[('25', outside)])
        reference = references[0]
        original = Path.stat
        def denied(p, *args, **kwargs):
            if p == reference:
                raise PermissionError('persistent fd EACCES')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', denied), patch.object(r.time, "sleep", lambda _seconds: None):
            ids = r.open_ids(proc, roots=(self.cache,))
        self.assertIsInstance(ids, set)  # completed without abort

    def test_persistent_fd_eacces_inside_roots_still_aborts(self):
        # Safety fence preserved: an unreadable fd whose target IS under a cleanup
        # root could be an in-use cache file, so the scan must still abort.
        inside = self.cache / 'busyfile'
        inside.write_text('x')
        proc, references = self.fd_owner(targets=[('25', inside)])
        reference = references[0]
        original = Path.stat
        def denied(p, *args, **kwargs):
            if p == reference:
                raise PermissionError('persistent fd EACCES')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', denied), patch.object(r.time, "sleep", lambda _seconds: None):
            with self.assertRaises(PermissionError):
                r.open_ids(proc, roots=(self.cache,))

    def test_transient_stale_fd_handle_retries_then_succeeds(self):
        # A /proc/<pid>/fd reference can momentarily stat ESTALE during fd
        # churn (deleted file on another filesystem); one boundary retry
        # resolves before the scan treats it as stale.
        path = self.candidate(self.cache, 'busy', 40)
        opened_file = path / 'nested/data'
        proc, references = self.fd_owner(targets=[('51', opened_file)])
        reference = references[0]
        original = Path.stat
        calls = []
        def stale(p, *args, **kwargs):
            if p == reference:
                calls.append(p)
                if len(calls) == 1:
                    raise OSError(errno.ESTALE, 'transient fd handle')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', stale), patch.object(r.time, "sleep", lambda _seconds: None):
            ids = r.open_ids(proc)
        self.assertEqual(calls, [reference, reference])
        self.assertIn(r.identity(opened_file.stat()), ids)

    def test_persistent_stale_fd_outside_roots_is_skipped(self):
        # A persistent ESTALE whose readlink target is provably outside every
        # cleanup root (e.g. a deleted torrent download) cannot be a cache
        # file; skip it instead of aborting the whole GC.
        outside = self.base / 'data' / 'deleted.mkv'
        proc, references = self.fd_owner(targets=[('51', outside)])
        reference = references[0]
        original = Path.stat
        def stale(p, *args, **kwargs):
            if p == reference:
                raise OSError(errno.ESTALE, 'Stale file handle')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', stale), patch.object(r.time, "sleep", lambda _seconds: None):
            ids = r.open_ids(proc, roots=(self.cache,))
        self.assertIsInstance(ids, set)

    def test_persistent_stale_fd_inside_roots_still_aborts(self):
        # Safety fence preserved: a stale fd whose target could be a cache
        # file still refuses the scan instead of guessing.
        inside = self.cache / 'busyfile'
        inside.write_text('x')
        proc, references = self.fd_owner(targets=[('51', inside)])
        reference = references[0]
        original = Path.stat
        def stale(p, *args, **kwargs):
            if p == reference:
                raise OSError(errno.ESTALE, 'Stale file handle')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', stale), patch.object(r.time, "sleep", lambda _seconds: None):
            with self.assertRaises(OSError) as caught:
                r.open_ids(proc, roots=(self.cache,))
        self.assertEqual(caught.exception.errno, errno.ESTALE)

    def mount_owner(self, pid='self', mountpoint='/', device=None, *, namespace=None, chroot=None):
        proc = self.base / 'proc'
        owner = proc / pid
        (owner / 'ns').mkdir(parents=True, exist_ok=True)
        if namespace is None:
            (owner / 'ns/mnt').touch()
        else:
            shared = proc / 'namespaces' / namespace
            shared.parent.mkdir(parents=True, exist_ok=True)
            shared.touch(exist_ok=True)
            os.link(shared, owner / 'ns/mnt')
        if chroot is None:
            if not (owner / 'root').exists():
                (owner / 'root').symlink_to(self.base, target_is_directory=True)
        else:
            (self.base / chroot).mkdir(parents=True, exist_ok=True)
            (owner / 'root').symlink_to(self.base / chroot, target_is_directory=True)
        device = self.cache.stat().st_dev if device is None else device
        record = (f'1 0 {os.major(device)}:{os.minor(device)} / {mountpoint} '
                  'rw - xfs fixture rw\n')
        (owner / 'mountinfo').write_text(record)
        return proc, owner

    def test_unrelated_inaccessible_mount_is_not_statted(self):
        proc, owner = self.mount_owner(mountpoint='/unrelated',
                                      device=self.cache.stat().st_dev ^ 1)
        unrelated = owner / 'root/unrelated'
        original = Path.stat
        touched = []
        def metadata(path, *args, **kwargs):
            if path == unrelated:
                touched.append(path)
                raise PermissionError('fixture unrelated filesystem')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'stat', metadata):
            try:
                mounted = r.mount_ids(self.cache.stat().st_dev, proc)
            except PermissionError as error:
                self.fail(f'provably unrelated mount root was accessed: {error}')
        self.assertEqual(mounted, set())
        self.assertEqual(touched, [])

    def test_unrelated_nsfs_opaque_root_is_not_resolved(self):
        proc, owner = self.mount_owner(mountpoint='/run/netns/fixture',
                                      device=os.makedev(0, 5))
        # Linux fs/namespace.c show_mountinfo() uses seq_dentry(); nsfs's
        # fs/nsfs.c ns_dname() emits an opaque namespace object, not a path.
        (owner / 'mountinfo').write_text(
            '1 0 0:5 net:[4026532000] /run/netns/fixture rw - nsfs nsfs rw\n')
        original = Path.stat
        def metadata(path, *args, **kwargs):
            if path == owner / 'root' or owner / 'root' in path.parents:
                self.fail(f'unrelated nsfs mount was resolved: {path}')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'stat', metadata):
            self.assertEqual(r.mount_ids(os.makedev(8, 1), proc), set())

    def test_mountinfo_alias_resolves_to_inode_in_other_namespace(self):
        path = self.candidate(self.cache, 'mounted', 40)
        proc = self.base / 'proc'
        for pid in ('self', '1', '123'):
            self.mount_owner(pid, '/alias\\040mount' if pid == '123' else '/')
        (self.base / 'alias mount').symlink_to(path / 'nested', target_is_directory=True)
        self.assertIn(r.identity((path / 'nested').stat()), r.mount_ids(self.cache.stat().st_dev, proc))
        self.run_retention(execute=True, mounts=lambda: r.mount_ids(self.cache.stat().st_dev, proc))
        self.assertTrue(path.exists())

    def test_chrooted_empty_mountinfo_uses_full_root_sibling(self):
        path = self.candidate(self.cache, 'mounted', 40)
        proc, _ = self.mount_owner()
        _, chroot = self.mount_owner('123', namespace='dovecot', chroot='chroot')
        (chroot / 'mountinfo').write_text('')
        self.mount_owner('124', namespace='dovecot', mountpoint='/alias\\040mount')
        (self.base / 'alias mount').symlink_to(path / 'nested', target_is_directory=True)
        original_iterdir = Path.iterdir
        def ordered(p):
            if p == proc:
                return iter([p / '123', p / '124'])
            return original_iterdir(p)
        with patch.object(Path, 'iterdir', ordered):
            mounted = r.mount_ids(self.cache.stat().st_dev, proc)
        self.assertIn(r.identity((path / 'nested').stat()), mounted)

    def test_chrooted_only_mount_namespace_refuses(self):
        self.mount_owner()
        _, chroot = self.mount_owner('123', namespace='dovecot', chroot='chroot')
        (chroot / 'mountinfo').write_text('')
        with self.assertRaisesRegex(r.Refuse, 'empty mountinfo'):
            r.mount_ids(self.cache.stat().st_dev, self.base / 'proc')

    def test_relevant_mount_access_and_metadata_fail_closed(self):
        self.mount_owner()
        proc, owner = self.mount_owner('123', mountpoint='/relevant')
        target = owner / 'root/relevant'
        original_stat, original_read = Path.stat, Path.read_text
        for denied in (target, owner / 'ns/mnt', owner / 'mountinfo'):
            with self.subTest(denied=denied):
                def metadata(path, *args, **kwargs):
                    if path == denied:
                        raise PermissionError('fixture relevant metadata')
                    return original_stat(path, *args, **kwargs)
                def read(path, *args, **kwargs):
                    if path == denied:
                        raise PermissionError('fixture mountinfo')
                    return original_read(path, *args, **kwargs)
                with patch.object(Path, 'stat', metadata), patch.object(Path, 'read_text', read):
                    with self.assertRaises(PermissionError):
                        r.mount_ids(self.cache.stat().st_dev, proc)
        # A missing relevant mount with a still-live namespace is not an exit race.
        with self.assertRaises(FileNotFoundError):
            r.mount_ids(self.cache.stat().st_dev, proc)

    def test_malformed_mountinfo_refuses_even_for_unrelated_device(self):
        proc, owner = self.mount_owner(device=self.cache.stat().st_dev ^ 1)
        valid = (owner / 'mountinfo').read_text()
        valid_device = valid.split()[2]
        malformed = ['', '1 0 0:1 / /', valid.replace(' - ', ' '),
                     valid.replace(' - ', ' - - '), valid + valid,
                     valid.replace(' / / ', ' / relative '),
                     valid.replace(' / / ', ' / /bad\\999 '),
                     valid.replace(' / / ', ' / /../escape ')]
        for device in ('unknown', '0', '0:1:2', '-1:2', '0:-1', '+0:1',
                       '00:1', '0:01', '０:1', '0:999999999999999999999'):
            malformed.append(valid.replace(valid_device, device, 1))
        for record in malformed:
            with self.subTest(record=record):
                (owner / 'mountinfo').write_text(record)
                with self.assertRaises(r.Refuse):
                    r.mount_ids(self.cache.stat().st_dev, proc)
        # Root path grammar is required on the cleanup device, not universally:
        # nsfs supplies opaque roots through the kernel's dentry-name callback.
        proc, owner = self.mount_owner()
        valid = (owner / 'mountinfo').read_text()
        for root in ('relative', r'/bad\999', '/../escape'):
            with self.subTest(root=root):
                (owner / 'mountinfo').write_text(valid.replace(' / / ', f' {root} / '))
                with self.assertRaises(r.Refuse):
                    r.mount_ids(self.cache.stat().st_dev, proc)

    def test_exited_process_mount_scan_races(self):
        proc, _ = self.mount_owner()
        _, owner = self.mount_owner('123')
        original_read, original_stat = Path.read_text, Path.stat
        expected = {r.identity(self.base.stat())}
        for phase in ('namespace', 'mountinfo', 'root'):
            with self.subTest(phase=phase):
                # Model a vanished process namespace, including ENOENT after read.
                def metadata(path, *args, **kwargs):
                    if path == owner / 'ns/mnt' and phase == 'namespace':
                        path.unlink()
                        raise FileNotFoundError('fixture exited namespace')
                    if path == owner / 'root' and phase == 'root':
                        (owner / 'ns/mnt').unlink()
                        raise ProcessLookupError('fixture exited process')
                    return original_stat(path, *args, **kwargs)
                def read(path, *args, **kwargs):
                    if path == owner / 'mountinfo' and phase == 'mountinfo':
                        (owner / 'ns/mnt').unlink()
                        raise FileNotFoundError('fixture exited process')
                    return original_read(path, *args, **kwargs)
                with patch.object(Path, 'stat', metadata), patch.object(Path, 'read_text', read):
                    self.assertEqual(r.mount_ids(self.cache.stat().st_dev, proc), expected)
                (owner / 'ns/mnt').touch()

    def test_default_scanner_uses_validated_fixture_filesystem(self):
        path = self.candidate(self.cache, 'old', 40)
        calls = []
        def scanner(device):
            calls.append(device)
            return set()
        with patch.object(r, 'mount_ids', scanner):
            self.run_retention(execute=True, mounts=None)
        self.assertEqual(calls, [self.cache.stat().st_dev] * 2)
        self.assertFalse(path.exists())
        (self.base / 'root-alias').symlink_to(self.cache, target_is_directory=True)
        with patch.object(r, 'mount_ids', self.fail), self.assertRaises(r.Refuse):
            r.retain(((self.base / 'root-alias', 30),), opened=set)
        original = Path.lstat
        def other_device(path, *args, **kwargs):
            st = original(path, *args, **kwargs)
            if path == self.cache:
                return SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev ^ 1)
            return st
        with patch.object(Path, 'lstat', other_device), patch.object(r, 'mount_ids', self.fail):
            with self.assertRaisesRegex(r.Refuse, 'share the same filesystem'):
                self.run_retention(mounts=None)
        path = self.candidate(self.cache, 'replaced-root', 40)
        def gate():
            changed.start()
        changed = patch.object(Path, 'lstat', other_device)
        self.addCleanup(changed.stop)
        with self.assertRaisesRegex(r.Refuse, 'root filesystem changed'):
            self.run_retention(execute=True, gate=gate)
        changed.stop()
        self.assertTrue(path.exists())

    def test_incomplete_proc_scan_and_unreachable_target_fail_closed(self):
        path = self.candidate(self.cache, 'busy', 40)
        def denied():
            raise PermissionError('fixture unreadable proc')
        with self.assertRaises(PermissionError):
            self.run_retention(execute=True, opened=denied)
        with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
            self.run_retention(execute=True, used=lambda _: 80,
                               opened=lambda: {r.identity(path.stat())})
        self.assertTrue(path.exists())

    def test_recheck_before_delete_and_gate(self):
        path = self.candidate(self.cache, 'old', 40)
        calls = []
        def gate():
            calls.append(True)
            (path / 'new').write_text('race')
        with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
            self.run_retention(execute=True, gate=gate)
        self.assertEqual(calls, [True])
        self.assertTrue((path / 'nested/data').exists())

    def test_hardlinks_within_and_across_candidates(self):
        for cross_candidate in (False, True):
            with self.subTest(cross_candidate=cross_candidate):
                first = self.candidate(self.builds, 'first', 40)
                second = self.candidate(self.cache, 'second', 40)
                target = second / 'nested/link' if cross_candidate else first / 'nested/link'
                os.link(first / 'nested/data', target)
                self.run_retention(execute=True)
                self.assertFalse(first.exists())
                self.assertFalse(second.exists())

    def test_hardlink_mutations_still_rejected(self):
        for change in ('content', 'mtime', 'mode', 'inode'):
            with self.subTest(change=change):
                path = self.candidate(self.cache, change, 40)
                file = path / 'nested/data'
                os.link(file, path / 'nested/link')
                def gate():
                    if change == 'content':
                        file.write_text('changed content')
                    elif change == 'mtime':
                        os.utime(file, (self.now, self.now))
                    elif change == 'mode':
                        file.chmod(0o400)
                    else:
                        file.unlink()
                        file.write_text(change)
                with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
                    self.run_retention(execute=True, gate=gate)
                self.assertTrue(file.exists())
                # Do not let earlier subtests become candidates in the next one.
                for child in (path / 'nested').iterdir():
                    child.unlink()
                (path / 'nested').rmdir()
                path.rmdir()

    def test_proc_evidence_once_per_pass_and_rechecked(self):
        path = self.candidate(self.cache, 'old', 40)
        calls = {'open': 0, 'mount': 0}
        def opened():
            calls['open'] += 1
            return {r.identity((path / 'nested/data').stat())} if calls['open'] == 2 else set()
        def mounted():
            calls['mount'] += 1
            return set()
        with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
            self.run_retention(execute=True, opened=opened, mounts=mounted)
        self.assertEqual(calls, {'open': 2, 'mount': 2})
        self.assertTrue(path.exists())

    def test_streaming_synthetic_metadata_memory_and_order(self):
        # Fixed directory width, increasing total entries; no real bulk files or
        # recording mocks (their call history would itself grow with the tree).
        def measure(branches, reverse=False):
            visits = 0
            def metadata(name, *, dir_fd, follow_symlinks=False):
                nonlocal visits
                visits += 1
                parts = (*dir_fd, name)
                directory = len(parts) < 3
                inode = 1 if len(parts) == 1 else 2 + int(parts[1][1:]) * 513
                if not directory:
                    inode += 1 + int(parts[2][1:])
                return SimpleNamespace(st_dev=1, st_ino=inode, st_uid=0, st_gid=0,
                    st_mode=(stat.S_IFDIR if directory else stat.S_IFREG) | 0o700,
                    st_size=1, st_mtime=1 if directory else 2,
                    st_mtime_ns=1 if directory else 2, st_ctime_ns=3)
            def names(fd):
                result = ([f'd{i:04}' for i in range(branches)] if len(fd) == 1
                          else [f'f{i:04}' for i in range(512)])
                return result[::-1] if reverse else result
            with patch.object(r.os, 'open', lambda name, flags, *, dir_fd=None:
                              () if dir_fd is None else (*dir_fd, name)), \
                 patch.object(r.os, 'close', lambda fd: None), \
                 patch.object(r.os, 'stat', metadata), \
                 patch.object(r.os, 'fstat', lambda fd: metadata(fd[-1], dir_fd=fd[:-1])), \
                 patch.object(r.os, 'listdir', names):
                tracemalloc.start()
                try:
                    proof, latest = r.snapshot(Path('/synthetic/tree'), 1)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
            self.assertEqual(visits, 2 * (branches + 1) + branches * 512)
            self.assertEqual(latest, 2)
            self.assertEqual(len(proof[0]), 32)
            return proof, peak
        _, small = measure(8)
        proof, large = measure(128)
        reordered, _ = measure(128, reverse=True)
        self.assertEqual(proof, reordered)
        self.assertLess(large, small + 512 * 1024)
        self.assertLess(large, 2 * 1024 * 1024)
        print(f'streaming metadata peak bytes: 4096 files={small}, 65536 files={large}')

    def test_deletion_refuses_late_symlink_and_root_replacement(self):
        outside = self.base / 'outside'
        outside.write_text('preserve')
        for race in ('symlink', 'root'):
            path = self.candidate(self.cache, race, 40)
            proof, _ = r.snapshot(path, path.stat().st_dev)
            if race == 'symlink':
                (path / 'nested/data').unlink()
                (path / 'nested/data').symlink_to(outside)
            else:
                path.rename(path.with_name('moved'))
                path.mkdir()
            with self.assertRaises(r.Refuse):
                r.remove_tree(path, path.stat().st_dev, set(), set(), proof[1])
            self.assertEqual(outside.read_text(), 'preserve')


class UVTests(RetentionFixture):
    def uv(self, links=False):
        root = self.cache / 'uv'
        (root / 'archive-v0').mkdir(parents=True)
        (root / 'CACHEDIR.TAG').write_bytes(r.CACHE_TAG + b'\n')
        (root / '.lock').touch()
        payload = root / 'archive-v0/data'
        payload.write_text('cache')
        os.utime(payload, (1, 1))
        if links:
            (root / 'archive-v0/link').symlink_to(self.base / 'outside')
        return root

    def test_uv_owns_cache_layout_names_and_symlinks_are_structural(self):
        root = self.uv()
        buckets = ('files-v0', 'archive-v0', 'builds-v0', 'environments-v2', 'interpreter-v4',
                   'sdists-v9', 'simple-v21', 'wheels-v6', 'python-v0', 'binaries-v0',
                   'osv-v0', 'flat-index-v2', 'git-v0', 'wheels-v5', 'tools', 'tools-v0',
                   'unknown-v0')
        with patch.object(r, 'UV_ROOT', root), patch.object(r, 'ROOTS', self.roots):
            for bucket in buckets:
                (root / bucket).mkdir(exist_ok=True)
            (root / 'future-metadata').write_bytes(b'uv owned')
            self.assertTrue(r.uv_proof(root, root.stat().st_dev, set(), set()))
            (root / 'git-v1').symlink_to(root / 'git-v0')
            with self.assertRaisesRegex(r.Refuse, 'ordinary'):
                r.uv_proof(root, root.stat().st_dev, set(), set())
            (root / 'git-v1').unlink()
            os.mkfifo(root / 'python-v1')
            with self.assertRaisesRegex(r.Refuse, 'ordinary'):
                r.uv_proof(root, root.stat().st_dev, set(), set())

    def test_uv_exclusion_age_pressure_and_skip_cases(self):
        root = self.uv()
        with patch.object(r, 'qualify_uv', self.fail), patch.object(r, 'owned_uv', self.fail):
            self.run_retention(execute=True)
            self.run_retention(execute=True, used=lambda _: 66.99)
            self.run_retention(execute=False, used=lambda _: 80)
            old = self.candidate(self.builds, 'aged', 8)
            self.run_retention(execute=True, used=lambda _: 65 + 15 * old.exists())
        self.assertTrue((root / 'archive-v0/data').exists())
        with patch.object(r, 'qualify_uv', return_value=None), \
                patch.object(r, 'remove_tree', self.fail), \
                patch.object(r, 'owned_uv', return_value=(0, b'')) as native:
            with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
                self.run_retention(execute=True, used=lambda _: 80)
            native.assert_called_once()

    def test_native_argv_success_and_tool_namespaces_reclaimed(self):
        root = self.uv(links=True)
        aged = [self.candidate(self.cache, name, 40) for name in
                ('bun', 'cargo', 'tools', 'python')]
        def native(argv):
            self.assertEqual(argv, ['/usr/local/bin/uv', '--no-config', '--offline',
                                   '--no-python-downloads', 'cache', 'clean', '--cache-dir', str(root)])
            (root / 'archive-v0/data').unlink()  # Only the fake owner mutates UV.
            return 0, b''
        with patch.object(r, 'qualify_uv', return_value=None), patch.object(r, 'owned_uv', native):
            self.run_retention(execute=True, used=lambda _: 80 if (root / 'archive-v0/data').exists() else 65)
        # No namespace is pinned: aged tool/runtime dirs are reclaimed like any
        # other cache entry...
        self.assertTrue(all(not (p / 'nested/data').exists() for p in aged))
        # ...and the native UV clean still removes the UV cache payload.
        self.assertFalse((root / 'archive-v0/data').exists())

    def test_native_absent_failure_timeout_insufficient_and_reserve(self):
        with patch.object(r, 'qualify_uv', self.fail), patch.object(r, 'owned_uv', self.fail):
            with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
                self.run_retention(execute=True, used=lambda _: 80)
        root = self.uv()
        for outcome in ((9, b''), r.subprocess.TimeoutExpired('fixture', 1), (0, b'')):
            with self.subTest(outcome=outcome), patch.object(r, 'qualify_uv', return_value=None), \
                    patch.object(r, 'owned_uv', side_effect=outcome if isinstance(outcome, Exception) else None,
                                 return_value=outcome) as native:
                with self.assertRaises((r.Refuse, r.subprocess.TimeoutExpired)):
                    self.run_retention(execute=True, used=lambda _: 80)
                native.assert_called_once()
                self.assertTrue((root / 'archive-v0/data').exists())
        calls = 0
        def used(_):
            return 65 if calls else 80
        def native(_):
            nonlocal calls
            calls += 1
            return 0, b''
        with patch.object(r, 'qualify_uv', return_value=None), patch.object(r, 'owned_uv', native):
            with self.assertRaisesRegex(r.Refuse, 'cold reserve'):
                self.run_retention(execute=True, used=used, available=lambda _: r.COLD_RESERVE - 1)
        self.assertEqual(calls, 1)

    def test_uv_guard_refusals_and_revalidation(self):
        root = self.uv(links=True)
        for field in ('opened', 'mounts'):
            with self.subTest(field=field), patch.object(r, 'qualify_uv', self.fail):
                with self.assertRaisesRegex(r.Refuse, 'open/mounted'):
                    self.run_retention(execute=True, used=lambda _: 80,
                                       **{field: lambda: {r.identity((root / 'archive-v0/data').stat())}})
        with patch.object(r, 'qualify_uv', return_value=None), patch.object(r, 'owned_uv', self.fail):
            def gate():
                (root / 'archive-v0/data').write_text('changed')
            with self.assertRaisesRegex(r.Refuse, 'fingerprint changed'):
                self.run_retention(execute=True, used=lambda _: 80, gate=gate)
            def denied_gate():
                raise r.Refuse('stale claim')
            with self.assertRaisesRegex(r.Refuse, 'stale claim'):
                self.run_retention(execute=True, used=lambda _: 80, gate=denied_gate)
        for mutation in ('marker', 'replacement', 'root-link'):
            with self.subTest(mutation=mutation), patch.object(r, 'owned_uv', self.fail):
                if mutation == 'marker':
                    (root / 'CACHEDIR.TAG').write_text('invalid')
                elif mutation == 'root-link':
                    root.rename(self.base / 'saved-uv')
                    root.symlink_to(self.base / 'saved-uv')
                def qualify():
                    root.rename(self.base / 'replaced-uv')
                    root.mkdir()
                with patch.object(r, 'qualify_uv', qualify if mutation == 'replacement' else self.fail):
                    with self.assertRaises((r.Refuse, OSError)):
                        self.run_retention(execute=True, used=lambda _: 80)
                if mutation == 'marker':
                    (root / 'CACHEDIR.TAG').write_bytes(r.CACHE_TAG)
                elif mutation == 'replacement':
                    root.rmdir()
                    (self.base / 'replaced-uv').rename(root)
                elif mutation == 'root-link':
                    root.unlink()
                    (self.base / 'saved-uv').rename(root)
        with self.assertRaisesRegex(r.Refuse, 'wrong UV'):
            r.uv_proof(root, root.lstat().st_dev, set(), set())

    def test_qualified_binary_and_version(self):
        binary = self.base / 'uv-binary'
        binary.write_bytes(b'fixture binary')
        with patch.object(r, 'UV_BINARY', binary), patch.object(r, 'owned_uv') as native:
            with self.assertRaisesRegex(r.Refuse, 'unsupported UV binary'):
                r.qualify_uv()
            native.assert_not_called()
            with patch.object(r, 'UV_SHA256', r.hashlib.sha256(binary.read_bytes()).hexdigest()):
                for rc, output in ((0, b'uv 0.11.26\n'), (0, b'uv 0.11.25\n'), (2, b'uv 0.11.26\n')):
                    native.return_value = rc, output
                    if rc == 0 and output == b'uv 0.11.26\n':
                        r.qualify_uv()
                    else:
                        with self.assertRaisesRegex(r.Refuse, 'unsupported UV version'):
                            r.qualify_uv()
                self.assertEqual(native.call_args.args[0], [str(binary), '--version'])

    def test_owned_child_timeout_reaped_and_environment_scrubbed(self):
        real_popen = r.subprocess.Popen
        children = []
        def launch(*args, **kwargs):
            self.assertEqual(kwargs['env'], r.UV_ENV)
            self.assertEqual(kwargs['cwd'], '/')
            self.assertEqual(kwargs['stdin'], r.subprocess.DEVNULL)
            self.assertIsNone(kwargs['stdout'])
            self.assertNotIn('stderr', kwargs)
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child
        with patch.object(r.os, 'getpid', return_value=1), patch.object(r.subprocess, 'Popen', launch), \
                patch.dict(os.environ, {'UV_CONFIG_FILE': '/untrusted', 'HTTPS_PROXY': 'untrusted'}):
            with self.assertRaises(r.subprocess.TimeoutExpired):
                r.owned_uv(['/usr/bin/python3', '-B', '-c', 'import time; time.sleep(60)'], timeout=0.1)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        with self.assertRaises(ChildProcessError):
            os.waitpid(children[0].pid, os.WNOHANG)
        with patch.object(r.os, 'getpid', return_value=2), patch.object(r.subprocess, 'Popen', self.fail):
            with self.assertRaisesRegex(r.Refuse, 'private PID'):
                r.owned_uv(['never'])

    def test_native_fresh_open_mount_parent_link_and_device_guards(self):
        root = self.uv()
        with patch.object(r, 'UV_ROOT', root), patch.object(r, 'ROOTS', self.roots):
            with self.assertRaisesRegex(r.Refuse, 'filesystem changed'):
                r.uv_proof(root, root.stat().st_dev ^ 1, set(), set())
            with patch.object(r.os, 'statvfs', return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
                with self.assertRaisesRegex(r.Refuse, 'read-only'):
                    r.uv_proof(root, root.stat().st_dev, set(), set())
            alias = self.base / 'alias'
            alias.symlink_to(self.cache)
            with patch.object(r, 'UV_ROOT', alias / 'uv'), patch.object(r, 'ROOTS', ((self.builds, 7), (alias, 30))):
                with self.assertRaisesRegex(r.Refuse, 'ancestor'):
                    r.uv_proof(alias / 'uv', root.stat().st_dev, set(), set())
        for field in ('opened', 'mounts'):
            calls = 0
            def scan():
                nonlocal calls
                calls += 1
                return {r.identity(root.stat())} if calls > 1 else set()
            with self.subTest(field=field), patch.object(r, 'qualify_uv', return_value=None), \
                    patch.object(r, 'owned_uv', self.fail):
                with self.assertRaisesRegex(r.Refuse, 'open/mounted'):
                    self.run_retention(execute=True, used=lambda _: 80, **{field: scan})
            self.assertEqual(calls, 2)

    def test_owned_child_baseexception_and_unreaped_containment(self):
        primary = KeyboardInterrupt('fixture primary')
        class Child:
            stdout = None
            def __init__(self):
                self.trace = []
            def wait(self, *, timeout):
                self.trace.append(('wait', timeout))
                if len(self.trace) == 1:
                    raise primary
                raise r.subprocess.TimeoutExpired('fixture', timeout)
            def kill(self):
                self.trace.append(('kill',))
        child = Child()
        with patch.object(r.os, 'getpid', return_value=1), patch.object(r.subprocess, 'Popen', return_value=child):
            with self.assertRaises(KeyboardInterrupt) as caught:
                r.owned_uv(['fixture'])
        self.assertIs(caught.exception, primary)
        self.assertEqual(child.trace, [('wait', 330), ('kill',), ('wait', 5)])
        self.assertTrue(any('retirement UNPROVED' in note for note in primary.__notes__))

if __name__ == '__main__':
    unittest.main(verbosity=2)
