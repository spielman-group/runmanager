#####################################################################
#                                                                   #
# /tests/test_compiler_restart.py                                   #
#                                                                   #
# Copyright 2026, JQI                                               #
# Author: Ian Spielman                                              #
#                                                                   #
# This file is part of runmanager, in the labscript suite           #
# (see http://labscriptsuite.org), and is licensed under the        #
# Simplified BSD License. See the license.txt file in the root of   #
# the project for the full license.                                 #
#                                                                   #
#####################################################################
"""Restarting the compiler subprocess while a shot is compiling.

The subprocess is stood in for by a thread at the far end of real zprocess
queues, which are what process_tree.subprocess hands over. The rest is
runmanager's own.
"""
import faulthandler
import queue
import threading
import types
import unittest
from types import ModuleType
from unittest import mock

import pytest
import zmq
from qtutils.qt.QtWidgets import QApplication, QPushButton
from zprocess.process_tree import ReadQueue, WriteQueue
import runmanager
from runmanager import batch_compiler

# fixtures stubs the splash and does the guarded import of the application.
from fixtures import RunManager, main_module, wait_for

_qapplication = None


class FakeChild:
    """A compiler subprocess that answers each compile only once `release` is set."""

    def __init__(self, release=None):
        context = zmq.Context.instance()
        commands, to_child = context.socket(zmq.PULL), context.socket(zmq.PUSH)
        from_child, replies = context.socket(zmq.PULL), context.socket(zmq.PUSH)
        commands.bind(f'inproc://commands-{id(self)}')
        to_child.connect(f'inproc://commands-{id(self)}')
        from_child.bind(f'inproc://replies-{id(self)}')
        replies.connect(f'inproc://replies-{id(self)}')
        self.to_child, self.from_child = WriteQueue(to_child), ReadQueue(from_child)
        self.returncode = None
        self.compiled = []

        def mainloop():
            while True:
                request, data = commands.recv_pyobj()
                if request == 'quit':
                    # Heard during a compile, as the compiler's own thread hears it:
                    self.returncode = 0
                    return
                compiles.put(data[1])

        def compile_loop():
            while True:
                run_file = compiles.get()
                self.compiled.append(run_file)
                if release:
                    release.wait()
                if self.returncode is None:
                    replies.send_pyobj(['done', True, ''])

        compiles = queue.Queue()
        threading.Thread(target=mainloop, daemon=True).start()
        threading.Thread(target=compile_loop, daemon=True).start()

    def poll(self):
        return self.returncode


class RestartDuringCompileTests(unittest.TestCase):
    def test_a_restart_during_a_compile_does_not_wedge_later_compiles(self):
        global _qapplication
        if QApplication.instance() is None:
            _qapplication = QApplication([])
        # The old child's compile stays hung until the test is over, as one that
        # ignores the interrupt does, though the child still hears the quit:
        release = threading.Event()
        self.addCleanup(release.set)
        old, new = FakeChild(release), FakeChild()
        app = RunManager.__new__(RunManager)
        app.compiler_lock = threading.Lock()
        app.child_ready = threading.Event()
        app.child_ready.set()
        app.compile_interrupted = threading.Event()
        app.to_child, app.from_child, app.child = old.to_child, old.from_child, old
        app.output_box = types.SimpleNamespace(output=lambda *args, **kwargs: None, port=0)
        app.ui = types.SimpleNamespace(pushButton_restart_subprocess=QPushButton())
        spawn = mock.patch.object(
            main_module.process_tree,
            'subprocess',
            return_value=(new.to_child, new.from_child, new),
        )
        spawn.start()
        self.addCleanup(spawn.stop)
        # A deadlock in the restart would hang the run, so it exits with the
        # stacks instead:
        faulthandler.dump_traceback_later(30, exit=True)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)

        first = []
        threading.Thread(
            target=lambda: first.append(app.compile_run_file('e.py', 'first.h5')), daemon=True
        ).start()
        wait_for(lambda: old.compiled)
        # Waiting on compiler_lock when the restart frees the first compile, so
        # it is the next thing sent to a child:
        threading.Thread(
            target=app.compile_run_file, args=('e.py', 'later.h5'), daemon=True
        ).start()
        app.on_restart_subprocess_clicked()

        wait_for(lambda: new.compiled)
        self.assertEqual([success for success, _ in first], [False])
        self.assertEqual(old.compiled, ['first.h5'])
        self.assertEqual(new.compiled, ['later.h5'])


@pytest.mark.parametrize('encoding', ('utf-8', 'utf-8-sig', 'cp1252'))
def test_the_compiler_honours_script_encodings(tmp_path, encoding):
    shot = tmp_path / 'shot.h5'
    runmanager.make_single_run_file(str(shot), {}, {}, {}, 0, 1)
    processor = batch_compiler.BatchProcessor.__new__(batch_compiler.BatchProcessor)
    processor.script_module = ModuleType('__main__')
    processor.script_module_clean_dict = processor.script_module.__dict__.copy()
    processor.script_path = processor.script_source = None
    watcher = types.SimpleNamespace(lock=threading.Lock())
    script = tmp_path / 'experiment.py'
    source = (
        f'# coding: {encoding}\n'
        'from pathlib import Path\n'
        'Path(__file__).with_suffix(".txt").write_text("µs", encoding="utf-8")\n'
    )
    script.write_text(source, encoding=encoding)

    with mock.patch.object(batch_compiler, 'module_watcher', watcher, create=True):
        success, error = processor.compile(str(script), str(shot))

    assert success, error
    assert script.with_suffix('.txt').read_text(encoding='utf-8') == 'µs'


if __name__ == '__main__':
    unittest.main()
