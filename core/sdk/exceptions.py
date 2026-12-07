'''
silis/core/sdk/exceptions.py
Structured EDA Domain Exceptions for the Silis Platform.
'''
import sys
from typing import Any, Tuple, Union, Optional, List, Dict

if __name__ == "sdk.exceptions":
    sys.modules.setdefault("silis.core.sdk.exceptions", sys.modules[__name__])
elif __name__ == "silis.core.sdk.exceptions":
    sys.modules.setdefault("sdk.exceptions", sys.modules[__name__])

class SilisEDAError(Exception): pass
class DRCViolationError(SilisEDAError):
    def __init__(self, message: str = "", violation_count: int = 0, report_path: str = ""):
        self.violation_count = violation_count
        self.report_path = report_path
        if not message and violation_count:
            message = f"DRC check failed with {violation_count} violations ({report_path})"
        super().__init__(message or "DRC violation")
class PlacementContainmentError(DRCViolationError):
    def __init__(
        self,
        instance_name: str = "",
        inst_bbox: Any = None,
        container_bbox: Any = None,
        container_name: str = "core",
    ):
        self.instance_name = instance_name
        self.inst_bbox = inst_bbox
        self.container_bbox = container_bbox
        self.container_name = container_name
        msg = (
            f"PlacementContainmentError: '{instance_name}' bbox={inst_bbox} "
            f"exceeds {container_name} boundary {container_bbox}"
        )
        super().__init__(message=msg, violation_count=1)
class LVSViolationError(SilisEDAError):
    def __init__(self, message: str = "", mismatch_count: int = 0, report_path: str = ""):
        self.mismatch_count = mismatch_count
        self.report_path = report_path
        if not message and mismatch_count:
            message = f"LVS check failed with {mismatch_count} device/net mismatches ({report_path})"
        super().__init__(message or "LVS violation")
class TimingSlackViolationError(SilisEDAError):
    def __init__(self, message: str = "", wns: float = 0.0, tns: float = 0.0, corner: str = ""):
        self.wns = wns
        self.tns = tns
        self.corner = corner
        if not message and (wns or tns or corner):
            message = f"Timing slack violation: WNS = {wns:.3f} ns, TNS = {tns:.3f} ns (corner: {corner})"
        super().__init__(message or "Timing slack violation")
class AntennaViolationError(SilisEDAError):
    def __init__(self, message: str = "", pin_count: int = 0, report_path: str = ""):
        self.pin_count = pin_count
        self.report_path = report_path
        if not message and pin_count:
            message = f"Antenna check failed: {pin_count} damaged pins ({report_path})"
        super().__init__(message or "Antenna violation")
class PowerGridSynthesisError(SilisEDAError): pass
class RoutingOverflowError(SilisEDAError): pass
class OverlappingHaloError(SilisEDAError): pass
class MacroCollisionError(SilisEDAError): pass
class IllegalVoltageError(SilisEDAError): pass
class PipelineStateError(SilisEDAError): pass
class PipelineExecutionError(SilisEDAError):
    def __init__(self, step: str = "", exit_code: int = 1, message: str = "", **kwargs):
        step = step or kwargs.get("step_name", "")
        self.step = step
        self.step_name = step
        self.exit_code = exit_code
        self.message = message
        detail = f": {message}" if message else ""
        super().__init__(f"Pipeline step '{step}' failed (exit {exit_code}){detail}" if step else (message or "Pipeline execution failed"))
class GridLegalizationError(SilisEDAError): pass
class SignoffHandoffIntegrityError(SilisEDAError): pass
class FloorplanCollisionError(SilisEDAError): pass
