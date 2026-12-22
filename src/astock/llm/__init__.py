"""LLM 评级协议、统一证据包与不可变账本（P0-05A）。

模块划分：
- ``protocol``   —— llm-rating-v1 协议的 fail-closed Python 校验；
- ``canonical``  —— 确定性 canonical JSON / SHA-256 / evidence_id 收集；
- ``pool``       —— 热门池配置的严格只读加载；
- ``packet``     —— 严格时间截面统一证据包构建（只读库）；
- ``ledger``     —— 证据包幂等登记；
- ``importer``   —— llm-rating-v1 严格导入器（原子/幂等/fail-closed）。
"""

from .canonical import canonical_hash, canonical_json, collect_evidence_ids
from .importer import import_payload, import_payload_file
from .ledger import PacketIntegrityError, find_packet, register_packet, verify_packet_json, verify_stored_packet
from .packet import PACKET_SCHEMA_VERSION, PacketBuildError, build_stock_packet
from .protocol import ProtocolError, analysis_by_code, validate_payload

__all__ = [
    "PACKET_SCHEMA_VERSION",
    "PacketBuildError",
    "PacketIntegrityError",
    "ProtocolError",
    "analysis_by_code",
    "build_stock_packet",
    "canonical_hash",
    "canonical_json",
    "collect_evidence_ids",
    "find_packet",
    "import_payload",
    "import_payload_file",
    "register_packet",
    "validate_payload",
    "verify_packet_json",
    "verify_stored_packet",
]
