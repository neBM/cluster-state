#!/usr/bin/env python3
"""Focused stdlib retention/admission fixtures; never perform host cleanup."""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import textwrap
import tracemalloc
from types import SimpleNamespace
import unittest
import urllib.parse
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / 'infrastructure/shared-services/gitlab-runner/ci'
spec = importlib.util.spec_from_file_location('retention', CI / 'cache-retention.py')
assert spec is not None and spec.loader is not None
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
admission_spec = importlib.util.spec_from_file_location('admission', CI / 'maintenance-admission.py')
assert admission_spec is not None and admission_spec.loader is not None
a = importlib.util.module_from_spec(admission_spec)
admission_spec.loader.exec_module(a)

