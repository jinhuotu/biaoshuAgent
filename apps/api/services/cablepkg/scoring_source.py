"""Backward-compatible import for scoring_source."""

import sys

from api.services.tender_shared import scoring_source as _impl

sys.modules[__name__] = _impl
