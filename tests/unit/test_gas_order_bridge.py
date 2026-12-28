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

// 2. Raw JSON fallback + Google Docs native code-block chip (\uec03...\uec02) + bare JSON after prose with stray quote
const raw = bridge.extractOrderJsonFromText('  {{ "as_of": "2026-12-25", "decisions": [] }}  ');
assert.equal(raw.as_of, '2026-12-25');

const gdocChip = '三、标准交易指令\\n\\uec03' + JSON.stringify({{
  account_id: 'deyong_daily',
  as_of: '2026-12-28',
  track: 'A_daily',
  decisions: [{{ code: '600036', action: '买入建仓', trigger_price_low: 43.7, trigger_price_high: 44.25, target_weight_pct: 20 }}],
}}, null, 2) + '\\n\\uec02';
const chipParsed = bridge.validateOrderPayload(bridge.extractOrderJsonFromText(gdocChip), bridge.CONFIG.ACCOUNTS, 'A_daily');
assert.equal(chipParsed.account_id, 'deyong_daily');
assert.equal(chipParsed.as_of, '2026-12-28');
assert.equal(chipParsed.decisions[0].code, '600036');

const bareWithStrayQuote = '说明：“未闭合英文引号" 干扰文本\\n' + JSON.stringify({{
  account_id: 'deyong_daily',
  as_of: '2026-12-28',
  decisions: [{{ code: '601225', action: '观望不动' }}],
}});
const bareParsed = bridge.validateOrderPayload(bridge.extractOrderJsonFromText(bareWithStrayQuote), bridge.CONFIG.ACCOUNTS, 'A_daily');
assert.equal(bareParsed.decisions[0].code, '601225');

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

// 5. resolveTargetAccountId strict authorization & conflict guard (P0-03)
const cfg = Object.assign({{}}, bridge.CONFIG, {{
  ADMIN_EMAILS: ['admin@example.com'],
  ALLOWED_SENDERS: {{
    'admin@example.com': ['*'],
    'partner@example.com': ['liuhongjing_daily'],
  }},
  SENDER_TO_ACCOUNT: {{ 'partner@example.com': 'liuhongjing_daily' }},
}});
// Conflicting explicit declarations MUST throw
assert.throws(() =>
  bridge.resolveTargetAccountId({{ account_id: 'deyong_weekly' }}, {{ subjectAccountId: 'deyong_daily', senderEmail: 'admin@example.com' }}, cfg)
);
assert.throws(() =>
  bridge.resolveTargetAccountId({{ account_id: 'deyong_weekly' }}, {{ folderAccountId: 'deyong_daily' }}, cfg)
);
// Unauthorized sender or cross-account partner access MUST throw
assert.throws(() =>
  bridge.resolveTargetAccountId({{}}, {{ senderEmail: 'unknown@example.com' }}, cfg)
);
assert.throws(() =>
  bridge.resolveTargetAccountId({{ account_id: 'deyong_daily' }}, {{ senderEmail: 'partner@example.com' }}, cfg)
);
assert.throws(() =>
  bridge.resolveTargetAccountId({{}}, {{ folderAccountId: 'deyong_etf_weekly', senderEmail: 'partner@example.com' }}, cfg)
);
assert.throws(() =>
  bridge.resolveTargetAccountId({{}}, {{ filenameAccountId: 'xukai_daily', senderEmail: 'partner@example.com' }}, cfg)
);
assert.throws(() =>
  bridge.resolveTargetAccountId({{}}, {{ subjectAccountId: 'xukai_daily', senderEmail: 'partner@example.com' }}, cfg)
);
// Authorized partner targeting own account succeeds (explicit or inferred)
assert.equal(
  bridge.resolveTargetAccountId({{}}, {{ senderEmail: 'partner@example.com' }}, cfg),
  'liuhongjing_daily'
);
assert.equal(
  bridge.resolveTargetAccountId({{ account_id: 'liuhongjing_daily' }}, {{ subjectAccountId: 'liuhongjing_daily', senderEmail: 'partner@example.com' }}, cfg),
  'liuhongjing_daily'
);
// Admin can operate any configured account
assert.equal(
  bridge.resolveTargetAccountId({{ account_id: 'deyong_weekly' }}, {{ senderEmail: 'admin@example.com' }}, cfg),
  'deyong_weekly'
);
assert.equal(
  bridge.resolveTargetAccountId({{}}, {{ filenameAccountId: 'xukai_daily', senderEmail: 'admin@example.com' }}, cfg),
  'xukai_daily'
);
assert.deepEqual(bridge.getAllowedAccountsForSender('partner@example.com', cfg), ['liuhongjing_daily']);
assert.deepEqual(bridge.getAllowedAccountsForSender('unknown@example.com', cfg), []);

// 5b. validateOrderPayload rejects bad prices, inverted ranges, weight > 100, and track mismatch
assert.throws(() => bridge.validateOrderPayload({{
  as_of: '2026-12-25',
  decisions: [{{ code: '601225', action: '买入建仓', trigger_price_low: -1, target_weight_pct: 10 }}],
}}, bridge.CONFIG.ACCOUNTS));
assert.throws(() => bridge.validateOrderPayload({{
  as_of: '2026-12-25',
  decisions: [{{ code: '601225', action: '买入建仓', trigger_price_low: 12, trigger_price_high: 10, target_weight_pct: 10 }}],
}}, bridge.CONFIG.ACCOUNTS));
assert.throws(() => bridge.validateOrderPayload({{
  as_of: '2026-12-25',
  decisions: [{{ code: '601225', action: '买入建仓', target_weight_pct: 120 }}],
}}, bridge.CONFIG.ACCOUNTS));
assert.throws(() => bridge.validateOrderPayload({{
  account_id: 'deyong_daily',
  track: 'B_weekly',
  as_of: '2026-12-25',
  decisions: [],
}}, bridge.CONFIG.ACCOUNTS, 'A_daily'));

// 6. extractLatestBriefDate on real production header format
assert.equal(bridge.extractLatestBriefDate('# 生产级盘后投研数据底稿 v3\\n- **数据交易日**：`2026-12-25`\\n'), '2026-12-25');
assert.equal(bridge.extractLatestBriefDate('- **数据交易日**：2026-02-30'), null);
assert.equal(bridge.extractLatestBriefDate('无日期标题'), null);

// 7. hasExistingOrderForDate content-validated idempotency guard (broken placeholder MUST NOT block!)
const existing = [
  {{ name: 'TEMPLATE_ORDER.json', content: JSON.stringify({{ as_of: '2026-12-25', decisions: [] }}) }},
  {{ name: 'order_20261225.json', content: 'BROKEN NOT JSON {{{{' }},
  {{ name: 'order_20261224.json', content: JSON.stringify({{ account_id: 'deyong_daily', as_of: '2026-12-24', decisions: [] }}) }},
  {{ name: 'gemini_notes.md', content: '```json\\n{{"as_of":"2026-12-23","decisions":[]}}\\n```' }},
];
assert.equal(bridge.hasExistingOrderForDate(existing, '2026-12-24', 'deyong_daily', cfg), true);
assert.equal(bridge.hasExistingOrderForDate(existing, '2026-12-23', 'deyong_daily', cfg), true);
assert.equal(bridge.hasExistingOrderForDate(existing, '2026-12-25', 'deyong_daily', cfg), false);
assert.equal(bridge.hasExistingOrderForDate(existing, '2026-12-24', 'xukai_daily', cfg), false);

// 8. Pre-market window, monotonic date, and cloud receipt upsert
assert.equal(bridge.isPreMarketCheckWindow(8, 29, cfg), false);
assert.equal(bridge.isPreMarketCheckWindow(8, 30, cfg), true);
assert.equal(bridge.isPreMarketCheckWindow(9, 20, cfg), true);
assert.equal(bridge.isPreMarketCheckWindow(9, 21, cfg), false);
assert.equal(bridge.isLaterOrEqualDate('2026-12-26', '2026-12-26'), true);
assert.equal(bridge.isLaterOrEqualDate('2026-12-28', '2026-12-26'), true);
assert.equal(bridge.isLaterOrEqualDate('2026-12-19', '2026-12-26'), false);
const u1 = bridge.upsertCloudReceipt(null, 'deyong_daily', {{ as_of: '2026-12-25', file_sha256: 'abc', received_at: '2026-12-25 21:15:00' }});
assert.equal(u1.changed, true);
const u2 = bridge.upsertCloudReceipt(u1.data, 'deyong_daily', {{ as_of: '2026-12-25', file_sha256: 'abc', received_at: '2026-12-25 22:00:00' }});
assert.equal(u2.changed, false);
assert.equal(u2.data.receipts['2026-12-25'].received_at, '2026-12-25 21:15:00');
const u3 = bridge.upsertCloudReceipt(u1.data, 'deyong_daily', {{ as_of: '2026-12-26', file_sha256: 'def', received_at: '2026-12-26 21:15:00' }});
assert.equal(u3.changed, true);
assert.ok(u3.data.receipts['2026-12-26']);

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

    def test_03_review_bridge_helpers(self):
        js_code = f"""
const assert = require('node:assert/strict');
const bridge = require({str(GAS_SCRIPT)!r});

// 1. parseReviewFromFilename
assert.deepEqual(bridge.parseReviewFromFilename('REVIEW_20261226'), {{ dateTag: '20261226', isoDate: '2026-12-26' }});
assert.deepEqual(bridge.parseReviewFromFilename('REVIEW_20261226_redteam'), {{ dateTag: '20261226', isoDate: '2026-12-26' }});
assert.equal(bridge.parseReviewFromFilename('REVIEW_20260230'), null);
assert.equal(bridge.parseReviewFromFilename('ORDER_deyong_daily_20261226'), null);

// 2. parseReviewFromSubject
assert.equal(bridge.parseReviewFromSubject('[REVIEW][2026-12-26] 周度红队复盘'), '2026-12-26');
assert.equal(bridge.parseReviewFromSubject('[REVIEW][2026-02-30]'), null);
assert.equal(bridge.parseReviewFromSubject('普通邮件'), null);

// 3. extractLessonsFromReview under Section 四
const md = [
  '### 三、本周最佳决策 vs 最差决策解剖',
  '- [干扰项] 这条不能被抓进去',
  '### 四、经验沉淀条目（供月度复盘聚合）',
  '- [限价过保守] 688825 在 2026-12-24 挂低 2% 踏空后续 +6% -> 暂观察 / 待月度聚合',
  '- [止损过紧] 601225 在 2026-12-25 跌破止损后 T+5 反弹 -> 暂观察 / 待月度聚合',
  '### 五、下周风控关注点',
  '- 关注 QDII 溢价风险',
].join('\\n');
const lessons = bridge.extractLessonsFromReview(md);
assert.equal(lessons.length, 2);
assert.ok(lessons[0].startsWith('[限价过保守]'));
assert.ok(lessons[1].startsWith('[止损过紧]'));
assert.deepEqual(bridge.extractLessonsFromReview('没有第四节'), []);

// Fallback to plain bullets when no [tag] prefix exists in Section 四
const fallbackMd = '### 四、经验沉淀\\n- 第一条观察\\n- 第二条观察\\n### 五、下周\\n- 跳过';
assert.deepEqual(bridge.extractLessonsFromReview(fallbackMd), ['第一条观察', '第二条观察']);

// 4. hasUpgradeProposal (negation-safe)
assert.equal(bridge.hasUpgradeProposal('一切正常，【月度结论】维持当前版本不变（继续观察）', '[REVIEW][2026-12-26]'), false);
assert.equal(bridge.hasUpgradeProposal('样本不足，本月暂不建议升级版本，维持现状', '[REVIEW][2026-12-26]'), false);
assert.equal(bridge.hasUpgradeProposal('不建议升级版本', '[REVIEW][2026-12-26]'), false);
assert.equal(bridge.hasUpgradeProposal('【月度提案：建议升级】 建议调整止损规则', '[REVIEW][2026-12-26]'), true);
assert.equal(bridge.hasUpgradeProposal('正文无标记', '[REVIEW][2026-12-26][UPGRADE_PROPOSAL]'), true);
assert.equal(bridge.hasUpgradeProposal('已重复3次，建议升级版本到 v1.2', ''), true);

// 5. appendLessonsToLedger initialization & idempotent duplicate-date skip
const r1 = bridge.appendLessonsToLedger('', '2026-12-26', lessons);
assert.equal(r1.changed, true);
assert.ok(r1.content.includes('# 模拟盘红队复盘经验台账'));
assert.ok(r1.content.includes('## 2026-12-26'));
assert.ok(r1.content.includes('- [限价过保守]'));

// Same date again -> unchanged
const r2 = bridge.appendLessonsToLedger(r1.content, '2026-12-26', ['新的条目']);
assert.equal(r2.changed, false);

// New week date -> appended
const r3 = bridge.appendLessonsToLedger(r1.content, '2027-01-02', ['[换手过高] 频繁调仓 -> 暂观察']);
assert.equal(r3.changed, true);
assert.ok(r3.content.includes('## 2026-12-26'));
assert.ok(r3.content.includes('## 2027-01-02'));

// Empty lessons -> unchanged
assert.equal(bridge.appendLessonsToLedger(r1.content, '2027-01-09', []).changed, false);

console.log('GAS_REVIEW_TESTS_OK');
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
            f"Node 复盘单元测试失败: stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        self.assertIn("GAS_REVIEW_TESTS_OK", proc.stdout)

    def test_04_gmail_tag_scope_runtime_auth_and_privacy(self):
        # 1. Static privacy guard on tracked public script
        content = GAS_SCRIPT.read_text(encoding="utf-8")
        lower_content = content.lower()
        for forbidden_domain in ("@gmail.com", "@qq.com", "@163.com"):
            self.assertNotIn(
                forbidden_domain,
                lower_content,
                f"公开仓库脚本 {GAS_SCRIPT} 不得包含个人真实邮箱域名 {forbidden_domain}",
            )

        js_code = f"""
const assert = require('node:assert/strict');
const bridge = require({str(GAS_SCRIPT)!r});

// 2. Public CONFIG defaults are empty
assert.deepEqual(bridge.CONFIG.SENDER_TO_ACCOUNT, {{}});
assert.deepEqual(bridge.CONFIG.ADMIN_EMAILS, []);
assert.deepEqual(bridge.CONFIG.ALLOWED_SENDERS, {{}});
assert.deepEqual(bridge.CONFIG.ALLOWED_REVIEW_SENDERS, []);

// 3. Literal bracket tag checks prevent Gmail bracket-stripping false positives
assert.equal(bridge.hasLiteralReviewTag('[REVIEW][2026-12-26] 周度红队复盘'), true);
assert.equal(bridge.hasLiteralReviewTag('[review] lower case'), true);
assert.equal(bridge.hasLiteralReviewTag('[GitHub] Please review this sign in'), false);
assert.equal(bridge.hasLiteralReviewTag('Code review requested'), false);
assert.equal(bridge.hasLiteralReviewTag(''), false);
assert.equal(bridge.hasLiteralReviewTag(null), false);

assert.equal(bridge.hasLiteralOrderTag('[ORDER][deyong_daily] 2026-12-26'), true);
assert.equal(bridge.hasLiteralOrderTag('[order] plan'), true);
assert.equal(bridge.hasLiteralOrderTag('Amazon order confirmation'), false);
assert.equal(bridge.hasLiteralOrderTag('Your order has shipped'), false);
assert.equal(bridge.hasLiteralOrderTag(''), false);

// 4. buildScopedGmailQuery appends -label:error (once) and scopes from:(...)
const q1 = bridge.buildScopedGmailQuery(
  'subject:"[REVIEW]" -label:stock_reviews_processed newer_than:14d',
  ['Owner@Test.ORG', 'owner@test.org', 'dummy@example.com', 'not-an-email', 'Peer@Demo.NET'],
  'stock_reviews_error'
);
assert.equal(
  q1,
  'from:(owner@test.org OR peer@demo.net) (subject:"[REVIEW]" -label:stock_reviews_processed newer_than:14d -label:stock_reviews_error)'
);
const q2 = bridge.buildScopedGmailQuery(
  'subject:"[ORDER]" -label:stock_orders_error newer_than:7d',
  ['dummy@example.com', ''],
  'stock_orders_error'
);
assert.equal(q2, 'subject:"[ORDER]" -label:stock_orders_error newer_than:7d');

// 5. resolveRuntimeAuthConfig: single-user zero-config fallback without mutating baseConfig
const effCfg = bridge.resolveRuntimeAuthConfig(bridge.CONFIG, 'Deployer@Test.ORG', '');
assert.deepEqual(effCfg.ADMIN_EMAILS, ['deployer@test.org']);
assert.deepEqual(effCfg.ALLOWED_REVIEW_SENDERS, ['deployer@test.org']);
assert.deepEqual(effCfg.ALLOWED_SENDERS, {{ 'deployer@test.org': ['*'] }});
assert.deepEqual(bridge.CONFIG.ADMIN_EMAILS, []);

// 6. resolveRuntimeAuthConfig: merges ScriptProperties JSON & skips auto-promote when ADMIN_EMAILS present
const propsJson = JSON.stringify({{
  ADMIN_EMAILS: ['Boss@Test.ORG'],
  SENDER_TO_ACCOUNT: {{ 'Partner@Demo.NET': 'xukai_daily' }},
  ALLOWED_SENDERS: {{ 'Partner@Demo.NET': ['xukai_daily'] }},
  ALLOWED_REVIEW_SENDERS: ['Boss@Test.ORG'],
}});
const mergedCfg = bridge.resolveRuntimeAuthConfig(bridge.CONFIG, 'Other@Test.ORG', propsJson);
assert.deepEqual(mergedCfg.ADMIN_EMAILS, ['boss@test.org']);
assert.deepEqual(mergedCfg.SENDER_TO_ACCOUNT, {{ 'partner@demo.net': 'xukai_daily' }});
assert.deepEqual(mergedCfg.ALLOWED_SENDERS, {{ 'partner@demo.net': ['xukai_daily'] }});
assert.deepEqual(mergedCfg.ALLOWED_REVIEW_SENDERS, ['boss@test.org']);

// Malformed ScriptProperties JSON gracefully falls back to deployer admin
const badPropsCfg = bridge.resolveRuntimeAuthConfig(bridge.CONFIG, 'Solo@Test.ORG', '{{broken');
assert.deepEqual(badPropsCfg.ADMIN_EMAILS, ['solo@test.org']);

console.log('GAS_SCOPE_AUTH_PRIVACY_OK');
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
            f"Node scope/auth/privacy 单元测试失败: stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        self.assertIn("GAS_SCOPE_AUTH_PRIVACY_OK", proc.stdout)

    def test_05_review_bridge_skips_non_literal_review_without_alert(self):
        js_code = f"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const code = fs.readFileSync({str(GAS_SCRIPT)!r}, 'utf8');
const alerts = [];
const addedLabels = [];
let capturedQuery = '';
const savedProps = {{}};

const fakeReviewsFolder = {{
  getFoldersByName: () => ({{ hasNext: () => true, next: () => fakeReviewsFolder }}),
  getFilesByName: () => ({{ hasNext: () => false }}),
  getFiles: () => ({{ hasNext: () => false }}),
  getFilesByType: () => ({{ hasNext: () => false }}),
}};
const fakeRootFolder = {{
  getFoldersByName: () => ({{ hasNext: () => true, next: () => fakeReviewsFolder }}),
  getFilesByType: () => ({{ hasNext: () => false }}),
}};

const noiseMsg = {{
  getId: () => 'm_noise',
  getSubject: () => '[GitHub] Please review this sign in',
  getFrom: () => 'noreply@github.com',
  getPlainBody: () => 'Please review this sign in from a new device',
  getDate: () => new Date('2026-12-28T00:00:00Z'),
}};
const unauthMsg = {{
  getId: () => 'm_unauth',
  getSubject: () => '[REVIEW][2026-12-26] Fake review',
  getFrom: () => 'attacker@evil.net',
  getPlainBody: () => '### 四、经验沉淀\\n- bad',
  getDate: () => new Date('2026-12-28T00:00:00Z'),
}};

const sandbox = {{
  console,
  Date,
  Math,
  Number,
  Object,
  Array,
  String,
  Boolean,
  Set,
  RegExp,
  JSON,
  Error,
  Logger: {{ log: () => {{}} }},
  MimeType: {{ GOOGLE_DOCS: 'doc', GOOGLE_SHEETS: 'sheet', PLAIN_TEXT: 'txt' }},
  Utilities: {{ formatDate: () => '2026-12-26' }},
  DriveApp: {{ getRootFolder: () => ({{ getFilesByType: () => ({{ hasNext: () => false }}) }}) }},
  PropertiesService: {{
    getScriptProperties: () => ({{
      getProperty: (k) => savedProps[k] || null,
      setProperty: (k, v) => {{ savedProps[k] = v; }},
    }}),
  }},
  Session: {{ getEffectiveUser: () => ({{ getEmail: () => 'owner@test.org' }}) }},
  GmailApp: {{
    getUserLabelByName: (name) => ({{ name }}),
    createLabel: (name) => ({{ name }}),
    search: (q) => {{
      capturedQuery = q;
      return [
        {{ getMessages: () => [noiseMsg], addLabel: (l) => addedLabels.push('noise:' + l.name) }},
        {{ getMessages: () => [unauthMsg], addLabel: (l) => addedLabels.push('unauth:' + l.name) }},
      ];
    }},
  }},
}};
vm.runInNewContext(code, sandbox);
const summary = {{ errors: [], reviewsArchived: [], upgradeProposals: [] }};
sandbox._runReviewBridge(fakeRootFolder, alerts, summary, false);

assert.equal(capturedQuery.startsWith('from:(owner@test.org) '), true);
assert.equal(capturedQuery.includes('-label:stock_reviews_error'), true);
// GitHub noise email is silently ignored: no alert, no error label!
assert.equal(addedLabels.includes('noise:stock_reviews_error'), false);
assert.equal(addedLabels.includes('noise:stock_reviews_processed'), false);
// Literal [REVIEW] from unauthorized sender is still rejected & labeled!
assert.equal(addedLabels.includes('unauth:stock_reviews_error'), true);
assert.equal(alerts.length, 1);
assert.ok(alerts[0].includes('attacker@evil.net'));
assert.ok(!alerts[0].includes('github'));

console.log('GAS_REVIEW_FILTER_OK');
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
            f"Node 复盘过滤回归失败: stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        self.assertIn("GAS_REVIEW_FILTER_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
