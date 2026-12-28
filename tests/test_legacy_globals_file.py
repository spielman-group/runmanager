#####################################################################
#                                                                   #
# /tests/test_legacy_globals_file.py                                #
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
import os
import shutil
import tempfile
import types
import unittest

import labscript_utils.h5_lock, h5py
import numpy as np

import runmanager
import runmanager.globals_file as globals_file
# fixtures stubs the splash and does the guarded import of the application.
from fixtures import RunManager


class LegacyGlobalsFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = os.path.join(directory, 'globals.h5')

    def test_opening_a_legacy_file_with_a_list_global_stores_nothing(self):
        # Preparsing guesses an expansion for every list-valued global and takes
        # a zip group from a global that is not a list, but a legacy HDF5 file is
        # read-only until converted, so opening one must store neither.
        with h5py.File(self.path, 'w') as f:
            group = f.create_group('globals/scans')
            group.attrs['x'] = '[1, 2, 3]'
            group.attrs['z'] = '3'
            group.create_group('units').attrs['x'] = ''
            group['units'].attrs['z'] = ''
            group.create_group('expansion').attrs['z'] = 'pair'
        preparse_state = types.SimpleNamespace(
            previous_evaled_globals={},
            previous_global_hierarchy={},
            previous_expansion_types={},
            previous_expansions={},
        )

        changed = RunManager.guess_expansion_modes(
            preparse_state,
            {'scans': self.path},
            {'scans': {'x': [1, 2, 3], 'z': 3}},
            {},
            {'x': '', 'z': 'pair'},
        )

        self.assertFalse(changed)

    def test_a_global_the_file_expands_arrives_as_a_scan(self):
        # An expansion is what made a global a scan when the file was written,
        # so the file keeps its scans and their shot count. A group written
        # before expansions were stored has no scans.
        with h5py.File(self.path, 'w') as f:
            group = f.create_group('globals/scans')
            units = group.create_group('units')
            expansions = group.create_group('expansion')
            for name, value, expansion in [
                ('x', '[1, 2, 3]', 'outer'),
                ('y', '[4, 5]', 'pair'),
                ('w', '6', ''),
            ]:
                group.attrs[name] = value
                units.attrs[name] = ''
                expansions.attrs[name] = expansion
            f.create_group('globals/older').attrs['v'] = '[7, 8]'

        groups = {'scans': self.path, 'older': self.path}
        self.assertEqual(
            runmanager.get_globals(groups),
            {
                'scans': {
                    'x': ('[1, 2, 3]', '', 'outer'),
                    'y': ('[4, 5]', '', 'pair'),
                    'w': ('6', '', ''),
                },
                'older': {'v': ('[7, 8]', '', '')},
            },
        )

    def test_a_converted_file_holds_the_globals_the_legacy_file_did(self):
        # Converting is how a legacy file becomes editable, and what runs must
        # not change with it: expressions, units, expansions and which globals
        # are scanned all come across.
        with h5py.File(self.path, 'w') as f:
            group = f.create_group('globals/scans')
            units = group.create_group('units')
            expansions = group.create_group('expansion')
            for name, value, unit, expansion in [
                ('x', '[1, 2, 3]', 'ms', 'outer'),
                ('y', '[4, 5]', 'V', 'pair'),
                ('w', '6', 'A', ''),
            ]:
                group.attrs[name] = value
                units.attrs[name] = unit
                expansions.attrs[name] = expansion
        converted = os.path.join(os.path.dirname(self.path), 'globals.toml')

        globals_file.convert_to_toml(self.path, converted)

        self.assertEqual(
            globals_file.get_globals_details({'scans': converted}),
            globals_file.get_globals_details({'scans': self.path}),
        )

    def test_a_legacy_bytes_path_and_fixed_length_attributes_are_read(self):
        with h5py.File(self.path, 'w') as file:
            group = file.create_group('globals/scans')
            group.attrs['x'] = np.bytes_('[1, 2]')
            group.create_group('units').attrs['x'] = np.bytes_('ms')
            group.create_group('expansion').attrs['x'] = np.bytes_('outer')
            group.attrs['fixed'] = np.bytes_('3')
            group['units'].attrs['fixed'] = np.bytes_('-')
            group['expansion'].attrs['fixed'] = np.bytes_('')

        groups = runmanager.get_all_groups(os.fsencode(self.path))
        self.assertEqual(runmanager.get_globals(groups), {'scans': {
            'x': ('[1, 2]', 'ms', 'outer'),
            'fixed': ('3', '-', ''),
        }})

        legacy_path = os.fsencode(self.path)
        toml_path = os.path.splitext(self.path)[0] + '.toml'
        with self.subTest('file type'):
            self.assertTrue(globals_file.is_legacy_hdf5(legacy_path))
        with self.subTest('suggested conversion path'):
            self.assertEqual(globals_file.default_toml_path(legacy_path), toml_path)
        with self.subTest('conversion'):
            globals_file.convert_to_toml(legacy_path, os.fsencode(toml_path))
            self.assertEqual(
                runmanager.get_globals({'scans': toml_path}),
                runmanager.get_globals(groups),
            )
