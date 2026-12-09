"""Import the entire real package, including Python's parent/submodule binding."""
import ast
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_best_version_policy as flow_tests

ROOT = Path(__file__).parents[1]


class PackageImportTests(unittest.TestCase):
    def load_package(self, directory, name):
        flow = flow_tests.PluginFlowTests(methodName='runTest')
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        tree = ast.parse((directory / '__init__.py').read_text())
        modules = {}

        def module(path):
            if path not in modules:
                item = types.ModuleType(path)
                item.__path__ = []
                modules[path] = item
                parent, _, child = path.rpartition('.')
                if parent:
                    setattr(module(parent), child, item)
            return modules[path]

        # Replace only unavailable host/third-party dependencies. All relative
        # plugin modules, imports, class bodies and import order remain real.
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and not node.level and node.module:
                if node.module.split('.')[0] not in {'app', 'apscheduler', 'torrentool'}:
                    continue
                item = module(node.module)
                for alias in node.names:
                    value = flow.namespace.get(alias.name, Mock(name=alias.name))
                    if alias.name == '_PluginBase':
                        value = object
                    elif alias.name == 'schemas':
                        value = module('app.schemas')
                    setattr(item, alias.name, value)
        # Local installations need not have pytz; it is not used during import/check.
        modules['pytz'] = types.ModuleType('pytz')
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location(
                name, directory / '__init__.py', submodule_search_locations=[str(directory)])
            package = importlib.util.module_from_spec(spec)
            sys.modules[name] = package
            try:
                spec.loader.exec_module(package)
            finally:
                self.addCleanup(lambda: [sys.modules.pop(k, None) for k in list(sys.modules)
                                         if k == name or k.startswith(name + '.')])
        return package, flow

    def test_full_import_keeps_identity_module_and_callable_separate(self):
        for path, name in [(ROOT / 'rsssubscribe_smart', '_full_source_import'),
                           (ROOT / 'plugins.v2/rsssubscribesmart', '_full_release_import')]:
            with self.subTest(path=path):
                package, flow = self.load_package(path, name)
                self.assertIsInstance(package.identity, types.ModuleType)
                self.assertTrue(callable(package.media_dedupe_identity))
                self.assertIs(package.media_dedupe_identity, package.smart_guard.identity)
                self.assertEqual(package.media_dedupe_identity(flow.media), ('电视剧', 123))

    def test_old_import_collision_is_reproduced(self):
        original_read = Path.read_text
        def old_source(path, *args, **kwargs):
            text = original_read(path, *args, **kwargs)
            if path == ROOT / 'rsssubscribe_smart/__init__.py':
                text = text.replace('identity as media_dedupe_identity', 'identity')
            return text
        with patch.object(Path, 'read_text', old_source):
            # Compile the unaliased original import order using the same package loader.
            # SourceFileLoader reads bytes, so intercept its source bytes as well.
            import importlib.machinery
            original_data = importlib.machinery.SourceFileLoader.get_data
            def data(loader, path):
                value = original_data(loader, path)
                if path == str(ROOT / 'rsssubscribe_smart/__init__.py'):
                    return value.replace(b'identity as media_dedupe_identity', b'identity')
                return value
            with patch.object(importlib.machinery.SourceFileLoader, 'get_data', data):
                package, flow = self.load_package(ROOT / 'rsssubscribe_smart', '_old_collision_import')
        self.assertIsInstance(package.identity, types.ModuleType)
        with self.assertRaisesRegex(TypeError, 'not callable'):
            package.identity(flow.media)

    def test_fully_imported_check_and_clone_reach_v3_submission(self):
        package, flow = self.load_package(ROOT / 'rsssubscribe_smart', '_full_flow_import')
        # Use the existing host fixture but keep the alias obtained by full import.
        package.__dict__.update({k: v for k, v in flow.namespace.items()
                                 if k not in {'identity', 'media_dedupe_identity', 'RssSubscribeSmart'}})
        native = Mock()
        native.fetch.return_value = (b'torrent', ['Show.S01E01.mkv'], 'hash')
        native.submit.return_value = True
        package.NativeRound = Mock(return_value=native)
        package.list_download_history = Mock()
        package.MAX_QUERY_PAGE_SIZE = 100
        package.settings.CONFIG_PATH = Path('/unused-test')
        package.successful_transfers = Mock(return_value={})
        for cls in (package.RssSubscribeSmart,
                    type('RssSubscribeSmart2', (package.RssSubscribeSmart,), {})):
            plugin = cls()
            plugin.__dict__.update(flow.plugin.__dict__)
            plugin._address = 'test-feed'
            flow.saved.clear()
            flow.releases[:] = [{'title': 'Show S01E01 1080p', 'size': 100}]
            plugin.check()
        self.assertEqual(native.submit.call_count, 2)
        self.assertFalse(any("'module' object is not callable" in line for line in flow.logs))
