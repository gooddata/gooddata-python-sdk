# (C) 2026 GoodData Corporation
"""Load the A2A SDK without its warning about legacy tracing.

With OpenTelemetry installed, a2a-sdk warns on import that its legacy tracing is deprecated. This
client does not use that tracing; it traces turns itself (`OtelInstrumentation`). The package
imports this module before anything else, so the warning reaches neither your logs nor a test
run that treats warnings as errors. Other warnings from the SDK pass as usual.
"""

import importlib
import warnings

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="Legacy A2A tracing is deprecated", category=DeprecationWarning)
    importlib.import_module("a2a.utils.telemetry")
