"""`python -m vidgrab ...`: the same as the `vidgrab` command."""

import sys

from .cli import main

sys.exit(main())
