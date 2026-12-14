# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
import os
import pathlib
import shutil
import sys
import tempfile
from unittest.case import skipIf
from unittest.mock import patch

from tests.utils import testutils
from tests.utils.constants import (
    DEDICATED_DOCKER_TEST,
    PYAZURE_INTEGRATION_TEST,
    PYAZURE_WORKER_DIR,
)

from azure_functions_worker.utils.common import is_envvar_true

REQUEST_TIMEOUT_SEC = 120


def _platform_dir_name() -> str:
    if sys.platform == 'win32':
        return 'WINDOWS'
    if sys.platform == 'darwin':
        return 'OSX'
    return 'LINUX'


@skipIf(is_envvar_true(DEDICATED_DOCKER_TEST),
        'Docker tests use the worker shipped in the image.')
@skipIf(is_envvar_true(PYAZURE_INTEGRATION_TEST),
        'Integration tests use the Core Tools worker directory.')
class TestMultiprocessingSpawnFunctions(testutils.WebHostTestCase):
    """Regression tests for multiprocessing spawn on all worker models.

    Classic/proxy workers need ``__main__`` preserved during dependency
    cleanup; R2P2 must restore the Python executable after handing off to its
    native launcher. The production-like worker directory exercises both.
    """
    project_root = testutils.E2E_TESTS_ROOT / 'multiprocessing_functions'

    @classmethod
    def setUpClass(cls):
        cls._worker_root = tempfile.mkdtemp()
        source_worker_dir = (
            testutils.R2P2_PATH
            if sys.version_info[:2] >= testutils.R2P2_MIN_VERSION
            else testutils.WORKER_PATH
        )
        cls.worker_dir = pathlib.Path(cls._worker_root).resolve().joinpath(
            'python',
            f'{sys.version_info.major}.{sys.version_info.minor}',
            _platform_dir_name(),
            'X64')
        shutil.copytree(source_worker_dir, cls.worker_dir)

        os_environ = os.environ.copy()
        os_environ[PYAZURE_WORKER_DIR] = str(cls.worker_dir)
        os_environ['PYTHON_ISOLATE_WORKER_DEPENDENCIES'] = '1'
        cls._patch_environ = patch.dict('os.environ', os_environ)
        cls._patch_environ.start()
        try:
            super().setUpClass()
        except Exception:
            cls._patch_environ.stop()
            shutil.rmtree(cls._worker_root, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._patch_environ.stop()
        shutil.rmtree(cls._worker_root, ignore_errors=True)

    @classmethod
    def get_script_dir(cls):
        return cls.project_root

    def _assert_main_preserved(self, result):
        self.assertTrue(result['main_present'])
        if sys.version_info[:2] >= testutils.R2P2_MIN_VERSION:
            return
        # Guards the test setup: the bug only reproduces when __main__ is
        # loaded from the worker dependency path.
        self.assertTrue(
            os.path.normcase(result['main_file']).startswith(
                os.path.normcase(str(self.worker_dir))),
            msg=f"__main__ was loaded from {result['main_file']!r}")

    def test_spawn_process(self):
        r = self.webhost.request('GET', 'spawn_process',
                                 timeout=REQUEST_TIMEOUT_SEC)
        self.assertEqual(r.status_code, 200, msg=r.text)
        result = r.json()
        self._assert_main_preserved(result)
        self.assertEqual(result['exit_code'], 0)

    def test_spawn_process_pool(self):
        r = self.webhost.request('GET', 'spawn_process_pool',
                                 timeout=REQUEST_TIMEOUT_SEC)
        self.assertEqual(r.status_code, 200, msg=r.text)
        result = r.json()
        self._assert_main_preserved(result)
        self.assertIsInstance(result['child_pid'], int)
        self.assertNotEqual(result['child_pid'], result['parent_pid'])
