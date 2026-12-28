"""Google Apps Script 订单桥接器（deploy/gas/bridge_orders_to_inbox.gs）纯函数单元测试。"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GAS_SCRIPT = REPO_ROOT / "deploy" / "gas" / "bridge_orders_to_inbox.gs"


class TestGasOrderBridge(unittest.TestCase):
    def test_01_node_syntax_check(self):
        proc = subprocess.run(
            ["node", "--input-type=commonjs", "--check"],
            input=GAS_SCRIPT.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"node --check 失败: stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

    def test_02_pure_helpers_behavior(self):
        js_code = f"""
const assert = require('node:assert/strict');
const bridge = require({str(GAS_SCRIPT)!r});

// 1. Multiple fenced blocks: picks last valid block containing as_of & decisions
const multiDoc = [
  '示例说明：',
  '```json',
  JSON.stringify({{ as_of: '2026-12-20', decisions: [{{ code: '601225', action: '观望不动' }}] }}),
  '```',
  '最终输出（含 BOM/NBSP）：',
  '\\ufeff```json\\u00a0',
  JSON.stringify({{ account_id: 'deyong_daily', as_of: '2026-12-25', decisions: [{{ code: '688825.SH', action: '买入建仓', target_weight_pct: 20 }}] }}),
  '```\\u200b',
].join('\\n');
const extracted = bridge.extractOrderJsonFromText(multiDoc);
assert.equal(extracted.as_of, '2026-12-25');
assert.equal(extracted.account_id, 'deyong_daily');

const validated = bridge.validateOrderPayload(extracted, bridge.CONFIG.ACCOUNTS);
assert.equal(validated.decisions[0].code, '688825');
assert.equal(validated.account_id, 'deyong_daily');

// 2. Raw JSON fallback
const raw = bridge.extractOrderJsonFromText('  {{ "as_of": "2026-12-25", "decisions": [] }}  ');
assert.equal(raw.as_of, '2026-12-25');

// 3. Reject invalid JSON / NaN / bad calendar date / duplicate code / invalid action
assert.throws(() => bridge.extractOrderJsonFromText('```json\\n{{"as_of":"2026-12-25","x":NaN,"decisions":[]}}\\n```'));
assert.throws(() => bridge.validateOrderPayload({{ as_of: '2026-02-30', decisions: [] }}, bridge.CONFIG.ACCOUNTS));
assert.throws(() => bridge.validateOrderPayload({{
  as_of: '2026-12-25',
  decisions: [
    {{ code: '601225', action: '持有不动' }},
    {{ code: '601225', action: '观望不动' }},
  ],
}}, bridge.CONFIG.ACCOUNTS));
assert.throws(() => bridge.validateOrderPayload({{
  as_of: '2026-12-25',
  decisions: [{{ code: '601225', action: '乱买卖' }}],
}}, bridge.CONFIG.ACCOUNTS));
assert.throws(() => bridge.validateOrderPayload({{
  account_id: '../evil',
  as_of: '2026-12-25',
  decisions: [],
}}, bridge.CONFIG.ACCOUNTS));

// 4. Filename / Subject / Email parsers
assert.deepEqual(bridge.parseAccountFromFilename('ORDER_deyong_daily_20261225'), {{ accountId: 'deyong_daily', dateTag: '20261225' }});
assert.deepEqual(bridge.parseAccountFromFilename('ORDER_deyong_etf_weekly_20261225_v2'), {{ accountId: 'deyong_etf_weekly', dateTag: '20261225' }});
assert.equal(bridge.parseAccountFromFilename('Random Doc'), null);
assert.equal(bridge.parseAccountFromSubject('[ORDER][liuhongjing_daily][2026-12-25] 今日计划'), 'liuhongjing_daily');
assert.equal(bridge.parseAccountFromSubject('普通邮件'), null);
assert.equal(bridge.extractEmailAddress('Partner Name <Partner@Example.COM>'), 'partner@example.com');
assert.equal(bridge.extractEmailAddress('xukai@example.com'), 'xukai@example.com');

// 5. resolveTargetAccountId priority & strict mismatch guard
const cfg = Object.assign({{}}, bridge.CONFIG, {{
  SENDER_TO_ACCOUNT: {{ 'partner@example.com': 'liuhongjing_daily' }},
}});
assert.equal(
  bridge.resolveTargetAccountId({{ account_id: 'deyong_weekly' }}, {{ subjectAccountId: 'deyong_daily', senderEmail: 'partner@example.com' }}, cfg),
  'deyong_weekly'
);
assert.equal(
  bridge.resolveTargetAccountId({{}}, {{ folderAccountId: 'deyong_etf_weekly', senderEmail: 'partner@example.com' }}, cfg),
  'deyong_etf_weekly'
);
assert.equal(
  bridge.resolveTargetAccountId({{}}, {{ filenameAccountId: 'xukai_daily', senderEmail: 'partner@example.com' }}, cfg),
  'xukai_daily'
);
assert.equal(
  bridge.resolveTargetAccountId({{}}, {{ subjectAccountId: 'xukai_daily', senderEmail: 'partner@example.com' }}, cfg),
  'xukai_daily'
);
assert.equal(
  bridge.resolveTargetAccountId({{}}, {{ senderEmail: 'partner@example.com' }}, cfg),
  'liuhongjing_daily'
);
assert.equal(
  bridge.resolveTargetAccountId({{}}, {{ senderEmail: 'unknown@example.com' }}, cfg),
  null
);
assert.throws(() => bridge.resolveTargetAccountId({{ account_id: 'deyong_weekly' }}, {{ folderAccountId: 'deyong_daily' }}, cfg));

// 6. extractLatestBriefDate on real production header format
assert.equal(bridge.extractLatestBriefDate('# 生产级盘后投研数据底稿 v3\\n- **数据交易日**：`2026-12-25`\\n'), '2026-12-25');
assert.equal(bridge.extractLatestBriefDate('- **数据交易日**：2026-02-30'), null);
assert.equal(bridge.extractLatestBriefDate('无日期标题'), null);

// 7. hasExistingOrderForDate idempotency guard (filename match + JSON as_of match; skips TEMPLATE_*)
const existing = [
  {{ name: 'TEMPLATE_ORDER.json', content: JSON.stringify({{ as_of: '2026-12-25', decisions: [] }}) }},
  {{ name: 'order_20261224.json', content: JSON.stringify({{ as_of: '2026-12-24', decisions: [] }}) }},
  {{ name: 'gemini_notes.md', content: '```json\\n{{"as_of":"2026-12-23","decisions":[]}}\\n```' }},
];
assert.equal(bridge.hasExistingOrderForDate(existing, '2026-12-24'), true);
assert.equal(bridge.hasExistingOrderForDate(existing, '2026-12-23'), true);
assert.equal(bridge.hasExistingOrderForDate(existing, '2026-12-25'), false);

console.log('GAS_BRIDGE_TESTS_OK');
"""
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 单元测试失败: stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        self.assertIn("GAS_BRIDGE_TESTS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
