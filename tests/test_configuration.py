#####################################################################
#                                                                   #
# /tests/test_configuration.py                                      #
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
"""The shots waiting in the queue, in a saved configuration."""
import os
import tempfile
import threading
import types
import unittest

from qtutils.qt.QtGui import QStandardItemModel
from qtutils.qt.QtWidgets import QApplication

# fixtures stubs the splash and does the guarded import of the application.
from fixtures import RunManager, load_main_ui
from runmanager.queueing import EMPTY_QUEUE_DEFAULT_LABSCRIPT, QueueController, QueueManager

_qapplication = None


class QueueInConfigurationTests(unittest.TestCase):
    def setUp(self):
        global _qapplication
        if QApplication.instance() is None:
            # Held for the life of the process: a QApplication that is garbage
            # collected takes every widget built under it down with it.
            _qapplication = QApplication([])
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def session(self, *shots):
        """Runmanager without its startup, with these shots in its queue."""
        app = RunManager.__new__(RunManager)
        app.ui = load_main_ui()
        app.init_config_window_title()
        app.groups_model = QStandardItemModel()
        app.axes_model = QStandardItemModel()
        app.currently_open_groups = {}
        app.analysis_submission = types.SimpleNamespace(
            get_save_data=dict, restore_save_data=lambda data: None
        )
        app.queue_controller = QueueController()
        app._default_shot_lock = threading.RLock()
        app._default_shot_generation = 0
        app._default_shot_ready = None
        app.queue_manager = QueueManager(
            app.queue_controller,
            lambda item, default_globals: None,
            lambda labscript_file, path: (True, ''),
            lambda path: None,
            lambda *args, **kwargs: None,
        )
        self.addCleanup(app.queue_manager.shutdown)
        app.setup_queue_tab()
        app.queue_empty_policy_combo.currentIndexChanged.connect(app.on_queue_empty_policy_changed)
        app.ui.lineEdit_default_labscript_file.textChanged.connect(
            app.on_default_labscript_file_text_changed
        )
        app.queue_manager.enqueue([{'path': shot, 'compiled': True} for shot in shots])
        return app

    def test_queued_shots_return_only_at_startup_but_queue_settings_load_every_time(self):
        a, b, c = (os.path.join(self.directory, f'{name}.h5') for name in 'abc')
        path = os.path.join(self.directory, 'runmanager.toml')
        closing = self.session(a, b)
        closing.queue_manager.set_paused(True)
        script = os.path.join(self.directory, 'default.py')
        closing.ui.lineEdit_default_labscript_file.setText(script)
        combo = closing.queue_empty_policy_combo
        combo.setCurrentIndex(combo.findData(EMPTY_QUEUE_DEFAULT_LABSCRIPT))
        closing.save_configuration(path)

        starting = self.session()
        starting.load_configuration(path, at_startup=True)
        self.assertEqual(starting.queue_controller.get_queue_paths(), [a, b])

        running = self.session(c)
        running.load_configuration(path)
        self.assertEqual(running.queue_controller.get_queue_paths(), [c])
        state = running.queue_controller.get_queue_state()
        self.assertTrue(state['paused'])
        self.assertEqual(state['default_labscript_file'], script)
        self.assertEqual(running.ui.lineEdit_default_labscript_file.text(), script)
        self.assertEqual(state['empty_queue_policy'], EMPTY_QUEUE_DEFAULT_LABSCRIPT)
        self.assertEqual(running.queue_empty_policy_combo.currentData(), state['empty_queue_policy'])
