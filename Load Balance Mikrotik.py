#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mantido por compatibilidade: o gerador agora fica em mikrotik_pcc.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mikrotik_pcc import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
