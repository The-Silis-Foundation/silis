'''
silis/core/sdk/exceptions.py
Structured EDA Domain Exceptions for the Silis Platform.
'''
import sys
from typing import Tuple, Union, Optional, List, Dict

if __name__ == "sdk.exceptions":
    sys.modules.setdefault("silis.core.sdk.exceptions", sys.modules[__name__])
elif __name__ == "silis.core.sdk.exceptions":
    sys.modules.setdefault("sdk.exceptions", sys.modules[__name__])

class SilisEDAError(Exception): pass
class DRCViolationError(SilisEDAError): pass
class PlacementContainmentError(DRCViolationError): pass
class LVSViolationError(SilisEDAError): pass
class TimingSlackViolationError(SilisEDAError): pass
class AntennaViolationError(SilisEDAError): pass
class PowerGridSynthesisError(SilisEDAError): pass
class RoutingOverflowError(SilisEDAError): pass
class OverlappingHaloError(SilisEDAError): pass
class MacroCollisionError(SilisEDAError): pass
class IllegalVoltageError(SilisEDAError): pass
class PipelineStateError(SilisEDAError): pass
class PipelineExecutionError(SilisEDAError):
    def __init__(self, step: str = "", exit_code: int = 1, message: str = "", **kwargs):
        self.step = step
        self.exit_code = exit_code
        self.message = message
        detail = f": {message}" if message else ""
        super().__init__(f"Pipeline step '{step}' failed (exit {exit_code}){detail}" if step else (message or "Pipeline execution failed"))
class GridLegalizationError(SilisEDAError): pass
class SignoffHandoffIntegrityError(SilisEDAError): pass
class FloorplanCollisionError(SilisEDAError): pass
