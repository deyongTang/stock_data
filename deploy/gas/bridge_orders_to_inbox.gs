/**
 * A 股 / ETF 模拟盘「零 API Token」云端订单桥接器（Google Apps Script V8）
 *
 * 定位：仅做免费云端搬运与格式转换（不调用付费大模型 API、不执行撮合、不修改行情或账本）。
 * 三路兜底：
 *   - 通道 A（纯文本直通）：各账户 orders_inbox/ 下已有的 .json/.md/.txt 原样保留，不碰 mtime。
 *   - 通道 B1（收件箱 Google Doc）：扫描各账户 orders_inbox/ 下的 Google Doc，
 *              提取末尾有效 ```json 块并校验，写入纯文本 order_YYYYMMDD.json，
 *              随后将原 Doc 移至同级 processed_gdocs/（解析失败移至 failed_gdocs/ 并告警）。
 *   - 通道 B2（根目录命名 Google Doc）：扫描 stock_data_reports/ 根目录及「我的云端硬盘」根目录
 *              中严格匹配 ORDER_<account_id>_YYYYMMDD* 命名规则的 Google Doc，路由入对应收件箱并归档。
 *   - 通道 C（Gmail 定时任务邮件）：检索带 [ORDER] 标题或同时含 "decisions"/"as_of" 的未处理邮件，
 *              按 JSON account_id -> 标题 [ORDER][<account_id>] -> SENDER_TO_ACCOUNT 路由入箱并打标防重。
 *
 * 幂等保护：目标 orders_inbox/ 一旦已存在同 as_of 的纯文本订单文件，绝不覆盖、绝不重复写入第二份文件。
 * 盘前巡检：北京时间工作日 08:xx 触发时，核查 dailyRequired 账户是否缺单，异常/缺单汇总发送邮件提醒。
 *
 * 部署步骤：见 docs/operations/zero-api-auto-trading-setup.md
 */

const CONFIG = {
  ROOT_FOLDER_NAME: "stock_data_reports",
  ROOT_FOLDER_ID: "",
  PAPER_SUBPATH: ["paper_trading", "accounts"],
  ACCOUNTS: {
    deyong_daily: { track: "A_daily", dailyRequired: true },
    deyong_weekly: { track: "B_weekly", dailyRequired: false },
    deyong_etf_weekly: { track: "C_etf_weekly", dailyRequired: false },
    liuhongjing_daily: { track: "A_daily", dailyRequired: false },
    xukai_daily: { track: "A_daily", dailyRequired: false },
  },
  // 私有邮箱路由与白名单：公开仓库保持为空默认。
  // 可在私有 GAS 编辑器直接填写，或通过 ScriptProperties 的 BRIDGE_SENDER_CONFIG_JSON 注入；
  // 若 ADMIN_EMAILS 为空，运行时自动将当前部署者（Session.getEffectiveUser().getEmail()）设为单人管理员。
  SENDER_TO_ACCOUNT: {},
  ADMIN_EMAILS: [],
  ALLOWED_SENDERS: {},
  ALLOWED_REVIEW_SENDERS: [],
  GMAIL_SEARCH_QUERY: '(subject:"[ORDER]" OR ("decisions" AND "as_of")) -label:stock_orders_processed newer_than:7d',
  PROCESSED_GMAIL_LABEL: "stock_orders_processed",
  ERROR_GMAIL_LABEL: "stock_orders_error",
  TIMEZONE: "Asia/Shanghai",
  ADMIN_ALERT_EMAIL: "",
  MISSING_ALERT_HOUR_SHANGHAI: 8,
  PRE_MARKET_WINDOW_START: "08:30",
  PRE_MARKET_WINDOW_END: "09:20",
  REVIEWS_SUBPATH: ["paper_trading", "reviews"],
  REVIEW_GMAIL_SEARCH_QUERY: 'subject:"[REVIEW]" -label:stock_reviews_processed newer_than:14d',
  PROCESSED_REVIEW_GMAIL_LABEL: "stock_reviews_processed",
  ERROR_REVIEW_GMAIL_LABEL: "stock_reviews_error",
};

const VALID_ACTIONS = [
  "买入建仓",
  "逢低加仓",
  "持有不动",
  "逢高减仓",
  "清仓止损",
  "观望不动",
];

const _ACCOUNT_ID_RE = /^[a-zA-Z0-9_-]+$/;
const _VALID_PLAIN_EXT_RE = /\.(json|md|txt)$/i;
const _BRIEF_DATE_RE = /数据交易日\*{0,2}[：:]\s*`?(\d{4}-\d{2}-\d{2})`?/;
const _FENCE_RE = /```(?:json)?\s*([\s\S]*?)```/gi;
const _FILENAME_ORDER_RE = /^ORDER_([a-zA-Z0-9_-]+)_(\d{8})(?:[^a-zA-Z0-9].*)?$/i;
const _SUBJECT_ORDER_RE = /\[ORDER\]\s*\[([a-zA-Z0-9_-]+)\]/i;
const _FILENAME_REVIEW_RE = /^REVIEW_(\d{8})(?:[^a-zA-Z0-9].*)?$/i;
const _SUBJECT_REVIEW_RE = /\[REVIEW\]\s*\[(\d{4}-\d{2}-\d{2})\]/i;
const _EMAIL_ANGLE_RE = /<([^<>@\s]+@[^<>@\s]+)>/;
const _EMAIL_PLAIN_RE = /([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})/;

// ============================================================================
// 纯函数工具层（零 GAS 全局依赖，支持 Node.js 直接单元测试）
// ============================================================================

/**
 * 校验 YYYY-MM-DD 是否为真实公历日期（拒绝 2026-02-30 等非法日期）。
 */
function isValidIsoDate(s) {
  if (typeof s !== "string") return false;
  const trimmed = s.trim();
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(trimmed);
  if (!m) return false;
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  if (month < 1 || month > 12 || day < 1 || day > 31) return false;
  const dt = new Date(Date.UTC(year, month - 1, day));
  return (
    dt.getUTCFullYear() === year &&
    dt.getUTCMonth() === month - 1 &&
    dt.getUTCDate() === day
  );
}

/**
 * 规范化 6 位证券代码（允许可选 .SH / .SZ / .BJ 后缀）。
 */
function normalizeCode(raw) {
  if (typeof raw !== "string" && typeof raw !== "number") {
    throw new Error("code 必须为 6 位数字字符串");
  }
  const s = String(raw).trim().toUpperCase();
  const stripped = s.replace(/\.(SH|SZ|BJ)$/, "");
  if (!/^\d{6}$/.test(stripped)) {
    throw new Error("非法证券代码：" + raw);
  }
  return stripped;
}

/**
 * 清理 Google Doc / Gmail 正文中常见的零宽字符、BOM、不间断空格与 CRLF。
 */
function sanitizeDocText(text) {
  if (typeof text !== "string") return "";
  return text
    .replace(/[\ufeff\u200b]/g, "")
    .replace(/\u00a0/g, " ")
    .replace(/\r\n/g, "\n")
    .replace(/\r/g, "\n");
}

/**
 * 从纯 JSON 或含 ```json 代码块的文本中提取最后一个含 as_of 与 decisions 的有效对象。
 */
function extractOrderJsonFromText(text) {
  const clean = sanitizeDocText(text);
  if (!clean.trim()) {
    throw new Error("文本内容为空");
  }

  // 优先级 1：标准 Markdown ```json 代码块（取最后一个有效块）
  const blocks = [];
  const re = new RegExp(_FENCE_RE.source, _FENCE_RE.flags);
  let match;
  while ((match = re.exec(clean)) !== null) {
    blocks.push(match[1]);
  }

  let lastErr = null;
  for (let i = blocks.length - 1; i >= 0; i--) {
    const candidate = blocks[i].trim();
    if (!candidate) continue;
    try {
      const parsed = JSON.parse(candidate);
      if (
        parsed &&
        typeof parsed === "object" &&
        !Array.isArray(parsed) &&
        Object.prototype.hasOwnProperty.call(parsed, "as_of") &&
        Array.isArray(parsed.decisions)
      ) {
        return parsed;
      }
    } catch (err) {
      lastErr = err;
    }
  }

  // 优先级 2：Google Docs 原生代码块芯片（\uec03 ... \uec02），取最后一个有效块
  const chipBlocks = [];
  const chipRe = /\uec03([\s\S]*?)\uec02/g;
  let chipMatch;
  while ((chipMatch = chipRe.exec(clean)) !== null) {
    chipBlocks.push(chipMatch[1]);
  }
  for (let c = chipBlocks.length - 1; c >= 0; c--) {
    const candidate = chipBlocks[c].trim();
    if (!candidate) continue;
    try {
      const parsed = JSON.parse(candidate);
      if (
        parsed &&
        typeof parsed === "object" &&
        !Array.isArray(parsed) &&
        Object.prototype.hasOwnProperty.call(parsed, "as_of") &&
        Array.isArray(parsed.decisions)
      ) {
        return parsed;
      }
    } catch (err) {
      lastErr = err;
    }
  }

  // 优先级 3：纯 JSON 文本（整份文件即 JSON 对象）
  const stripped = clean.trim();
  if (stripped.startsWith("{")) {
    try {
      const parsed = JSON.parse(stripped);
      if (
        parsed &&
        typeof parsed === "object" &&
        !Array.isArray(parsed) &&
        Object.prototype.hasOwnProperty.call(parsed, "as_of") &&
        Array.isArray(parsed.decisions)
      ) {
        return parsed;
      }
      throw new Error("JSON 对象缺少 as_of 或 decisions 数组");
    } catch (err) {
      throw new Error("JSON 解析失败：" + (err && err.message ? err.message : String(err)));
    }
  }

  // 优先级 4：弹性兜底（从后往前扫描行首/空白后的裸 `{...}` 平衡花括号 JSON 对象）
  const starts = [];
  for (let p = 0; p < clean.length; p++) {
    if (clean[p] === "{" && (p === 0 || /[\s\uec03]/.test(clean[p - 1]))) {
      starts.push(p);
    }
  }
  for (let s = starts.length - 1; s >= 0; s--) {
    const start = starts[s];
    let depth = 0;
    let inStr = false;
    let esc = false;
    let end = -1;
    let aborted = false;
    for (let j = start; j < clean.length; j++) {
      const ch = clean[j];
      if (inStr) {
        if (esc) {
          esc = false;
        } else if (ch === "\\") {
          esc = true;
        } else if (ch === '"') {
          inStr = false;
        } else if (ch === "\n") {
          aborted = true;
          break;
        }
      } else {
        if (ch === '"') {
          inStr = true;
        } else if (ch === "{") {
          depth++;
        } else if (ch === "}") {
          depth--;
          if (depth === 0) {
            end = j;
            break;
          }
        }
      }
    }
    if (aborted || end === -1) continue;
    const slice = clean.slice(start, end + 1);
    if (slice.indexOf('"as_of"') === -1 || slice.indexOf('"decisions"') === -1) {
      continue;
    }
    try {
      const parsed = JSON.parse(slice);
      if (
        parsed &&
        typeof parsed === "object" &&
        !Array.isArray(parsed) &&
        Object.prototype.hasOwnProperty.call(parsed, "as_of") &&
        Array.isArray(parsed.decisions)
      ) {
        return parsed;
      }
    } catch (err) {
      lastErr = err;
    }
  }

  const detail = lastErr ? "（" + lastErr.message + "）" : "";
  throw new Error("未找到含 as_of 与 decisions 字段的有效 ```json 代码块" + detail);
}

/**
 * 校验订单 JSON 结构与核心字段（含价格区间/仓位/赛道一致性），返回规范化浅拷贝对象。
 */
function validateOrderPayload(parsed, knownAccounts, expectedTrack) {
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("挂单 JSON 根节点必须为对象");
  }
  if (!isValidIsoDate(parsed.as_of)) {
    throw new Error("非法或缺失 as_of 日期：" + String(parsed.as_of));
  }
  const asOf = parsed.as_of.trim();

  if (!Array.isArray(parsed.decisions)) {
    throw new Error("decisions 必须为数组");
  }

  let normalizedAccountId = null;
  if (parsed.account_id !== undefined && parsed.account_id !== null) {
    if (typeof parsed.account_id !== "string") {
      throw new Error("account_id 必须为字符串");
    }
    const trimmedAid = parsed.account_id.trim();
    if (trimmedAid) {
      if (!_ACCOUNT_ID_RE.test(trimmedAid)) {
        throw new Error("非法 account_id：" + trimmedAid);
      }
      if (knownAccounts && !Object.prototype.hasOwnProperty.call(knownAccounts, trimmedAid)) {
        throw new Error("未知 account_id：" + trimmedAid);
      }
      normalizedAccountId = trimmedAid;
    }
  }

  if (parsed.track !== undefined && parsed.track !== null && String(parsed.track).trim() !== "") {
    const docTrack = String(parsed.track).trim();
    const targetTrack = expectedTrack || (
      normalizedAccountId && knownAccounts && knownAccounts[normalizedAccountId]
        ? knownAccounts[normalizedAccountId].track
        : null
    );
    if (targetTrack && docTrack !== targetTrack) {
      throw new Error("track 不一致：JSON 声明为 " + docTrack + "，但账户要求为 " + targetTrack);
    }
  }

  function _checkFinitePosPrice(val, fieldName) {
    if (val === undefined || val === null || val === "") return null;
    const num = Number(val);
    if (!Number.isFinite(num) || num <= 0) {
      throw new Error(fieldName + " 必须为有限正数：" + String(val));
    }
    return num;
  }

  const seenCodes = new Set();
  const normalizedDecisions = parsed.decisions.map(function (item, idx) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      throw new Error("decisions[" + idx + "] 必须为对象");
    }
    const code = normalizeCode(item.code);
    if (seenCodes.has(code)) {
      throw new Error("decisions 中存在重复标的：" + code);
    }
    seenCodes.add(code);
    const action = typeof item.action === "string" ? item.action.trim() : "";
    if (VALID_ACTIONS.indexOf(action) === -1) {
      throw new Error("decisions[" + idx + "] (" + code + ") 非法 action：" + String(item.action));
    }
    const tLow = _checkFinitePosPrice(item.trigger_price_low, "decisions[" + idx + "].trigger_price_low");
    const tHigh = _checkFinitePosPrice(item.trigger_price_high, "decisions[" + idx + "].trigger_price_high");
    if (tLow !== null && tHigh !== null && tLow > tHigh) {
      throw new Error("decisions[" + idx + "] (" + code + ") trigger_price_low > trigger_price_high");
    }
    _checkFinitePosPrice(item.take_profit_price, "decisions[" + idx + "].take_profit_price");
    _checkFinitePosPrice(item.stop_loss_price, "decisions[" + idx + "].stop_loss_price");
    if (item.target_weight_pct !== undefined && item.target_weight_pct !== null && item.target_weight_pct !== "") {
      const tw = Number(item.target_weight_pct);
      if (!Number.isFinite(tw) || tw < 0 || tw > 100) {
        throw new Error("decisions[" + idx + "] (" + code + ") target_weight_pct 必须在 [0, 100] 区间内");
      }
    }
    return Object.assign({}, item, {
      code: code,
      action: action,
    });
  });

  const result = Object.assign({}, parsed, {
    as_of: asOf,
    decisions: normalizedDecisions,
  });
  if (normalizedAccountId !== null) {
    result.account_id = normalizedAccountId;
  }
  return result;
}

/**
 * 从 Google Doc 文件名解析 ORDER_<account_id>_YYYYMMDD 约定。
 */
function parseAccountFromFilename(filename) {
  if (typeof filename !== "string") return null;
  const m = _FILENAME_ORDER_RE.exec(filename.trim());
  if (!m) return null;
  return {
    accountId: m[1],
    dateTag: m[2],
  };
}

/**
 * 从邮件标题解析 [ORDER][<account_id>] 标记。
 */
function parseAccountFromSubject(subject) {
  if (typeof subject !== "string") return null;
  const m = _SUBJECT_ORDER_RE.exec(subject);
  return m ? m[1] : null;
}

/**
 * 严格判断邮件标题是否包含字面量 [ORDER] 标记（规避 Gmail 搜索忽略方括号导致的误召回）。
 */
function hasLiteralOrderTag(subject) {
  return /\[ORDER\]/i.test(String(subject || ""));
}

/**
 * 严格判断邮件标题是否包含字面量 [REVIEW] 标记（规避 Gmail 搜索忽略方括号导致的误召回）。
 */
function hasLiteralReviewTag(subject) {
  return /\[REVIEW\]/i.test(String(subject || ""));
}

function _normalizeEmail(raw) {
  const s = String(raw || "").trim().toLowerCase();
  if (!s || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(s)) return "";
  return s;
}

function _uniqueEmails(arr) {
  const seen = {};
  const out = [];
  if (!Array.isArray(arr)) return out;
  for (let i = 0; i < arr.length; i++) {
    const e = _normalizeEmail(arr[i]);
    if (e && !seen[e]) {
      seen[e] = true;
      out.push(e);
    }
  }
  return out;
}

/**
 * 收窄 Gmail 检索表达式：排除失败标签并按白名单发件人过滤（忽略占位 @example.com），
 * 防止无关邮件（如 GitHub "review" 通知）占满搜索限额。
 */
function buildScopedGmailQuery(baseQuery, senderEmails, errorLabel) {
  let query = String(baseQuery || "").trim();
  const errLbl = String(errorLabel || "").trim();
  if (errLbl) {
    const negToken = "-label:" + errLbl;
    if (query.toLowerCase().indexOf(negToken.toLowerCase()) === -1) {
      query = query ? query + " " + negToken : negToken;
    }
  }
  const seen = {};
  const validSenders = [];
  if (Array.isArray(senderEmails)) {
    for (let i = 0; i < senderEmails.length; i++) {
      const e = _normalizeEmail(senderEmails[i]);
      if (!e || e.endsWith("@example.com") || seen[e]) continue;
      seen[e] = true;
      validSenders.push(e);
    }
  }
  if (validSenders.length > 0) {
    const fromClause = "from:(" + validSenders.join(" OR ") + ")";
    query = query ? fromClause + " (" + query + ")" : fromClause;
  }
  return query;
}

/**
 * 解析运行时权限配置：
 *   1. 优先合并 ScriptProperties JSON（BRIDGE_SENDER_CONFIG_JSON）中的 4 个权限字段；
 *   2. 若合并后 ADMIN_EMAILS 为空且 effectiveUserEmail 为有效邮箱，自动回退为当前部署者单人管理员模式。
 */
function resolveRuntimeAuthConfig(baseConfig, effectiveUserEmail, scriptPropsJson) {
  const base = baseConfig || CONFIG;
  const senderToAccount = {};
  if (base.SENDER_TO_ACCOUNT && typeof base.SENDER_TO_ACCOUNT === "object" && !Array.isArray(base.SENDER_TO_ACCOUNT)) {
    const keys = Object.keys(base.SENDER_TO_ACCOUNT);
    for (let i = 0; i < keys.length; i++) {
      const ek = _normalizeEmail(keys[i]);
      if (ek) senderToAccount[ek] = String(base.SENDER_TO_ACCOUNT[keys[i]] || "").trim();
    }
  }
  let adminEmails = _uniqueEmails(base.ADMIN_EMAILS);
  const allowedSenders = {};
  if (base.ALLOWED_SENDERS && typeof base.ALLOWED_SENDERS === "object" && !Array.isArray(base.ALLOWED_SENDERS)) {
    const keys = Object.keys(base.ALLOWED_SENDERS);
    for (let i = 0; i < keys.length; i++) {
      const ek = _normalizeEmail(keys[i]);
      if (ek && Array.isArray(base.ALLOWED_SENDERS[keys[i]])) {
        allowedSenders[ek] = base.ALLOWED_SENDERS[keys[i]].slice();
      }
    }
  }
  let allowedReviewSenders = _uniqueEmails(base.ALLOWED_REVIEW_SENDERS);

  if (typeof scriptPropsJson === "string" && scriptPropsJson.trim()) {
    try {
      const propsObj = JSON.parse(scriptPropsJson);
      if (propsObj && typeof propsObj === "object" && !Array.isArray(propsObj)) {
        if (propsObj.SENDER_TO_ACCOUNT && typeof propsObj.SENDER_TO_ACCOUNT === "object" && !Array.isArray(propsObj.SENDER_TO_ACCOUNT)) {
          const pKeys = Object.keys(propsObj.SENDER_TO_ACCOUNT);
          for (let i = 0; i < pKeys.length; i++) {
            const ek = _normalizeEmail(pKeys[i]);
            if (ek) senderToAccount[ek] = String(propsObj.SENDER_TO_ACCOUNT[pKeys[i]] || "").trim();
          }
        }
        if (Array.isArray(propsObj.ADMIN_EMAILS)) {
          adminEmails = _uniqueEmails(adminEmails.concat(propsObj.ADMIN_EMAILS));
        }
        if (propsObj.ALLOWED_SENDERS && typeof propsObj.ALLOWED_SENDERS === "object" && !Array.isArray(propsObj.ALLOWED_SENDERS)) {
          const aKeys = Object.keys(propsObj.ALLOWED_SENDERS);
          for (let i = 0; i < aKeys.length; i++) {
            const ek = _normalizeEmail(aKeys[i]);
            if (ek && Array.isArray(propsObj.ALLOWED_SENDERS[aKeys[i]])) {
              allowedSenders[ek] = propsObj.ALLOWED_SENDERS[aKeys[i]].slice();
            }
          }
        }
        if (Array.isArray(propsObj.ALLOWED_REVIEW_SENDERS)) {
          allowedReviewSenders = _uniqueEmails(allowedReviewSenders.concat(propsObj.ALLOWED_REVIEW_SENDERS));
        }
      }
    } catch (_err) {
      // 忽略非法 ScriptProperties JSON，避免阻断桥接器主流程
    }
  }

  const effEmail = _normalizeEmail(effectiveUserEmail);
  if (adminEmails.length === 0 && effEmail) {
    adminEmails = [effEmail];
    if (allowedReviewSenders.indexOf(effEmail) === -1) {
      allowedReviewSenders.push(effEmail);
    }
    allowedSenders[effEmail] = ["*"];
  }

  return Object.assign({}, base, {
    SENDER_TO_ACCOUNT: senderToAccount,
    ADMIN_EMAILS: adminEmails,
    ALLOWED_SENDERS: allowedSenders,
    ALLOWED_REVIEW_SENDERS: allowedReviewSenders,
  });
}

/**
 * 从 From 邮件头提取小写邮箱地址。
 */
function extractEmailAddress(fromHeader) {
  if (typeof fromHeader !== "string") return "";
  const angle = _EMAIL_ANGLE_RE.exec(fromHeader);
  if (angle) return angle[1].trim().toLowerCase();
  const plain = _EMAIL_PLAIN_RE.exec(fromHeader);
  return plain ? plain[1].trim().toLowerCase() : "";
}

/**
 * 返回指定发件人邮箱获准操作的账户列表（支持管理员 "*" 通配）。
 */
function getAllowedAccountsForSender(senderEmail, config) {
  const cfg = config || CONFIG;
  const accounts = cfg.ACCOUNTS || {};
  const allIds = Object.keys(accounts);
  if (!senderEmail) return [];
  const emailKey = String(senderEmail).trim().toLowerCase();
  const admins = (cfg.ADMIN_EMAILS || []).map(function (e) {
    return String(e || "").trim().toLowerCase();
  });
  if (admins.indexOf(emailKey) !== -1) {
    return allIds;
  }
  const allowMap = cfg.ALLOWED_SENDERS || {};
  if (!Object.prototype.hasOwnProperty.call(allowMap, emailKey)) {
    return [];
  }
  const entry = allowMap[emailKey];
  if (!Array.isArray(entry)) return [];
  if (entry.indexOf("*") !== -1) return allIds;
  return entry.filter(function (aid) {
    return Object.prototype.hasOwnProperty.call(accounts, aid);
  });
}

/**
 * 严格授权与冲突校验后解析目标账户 ID：
 *   1. 若存在 senderEmail，必须命中 ALLOWED_SENDERS / ADMIN_EMAILS 白名单；
 *   2. 所有显式账户声明（JSON / 目录 / 文件名 / 邮件标题）必须完全一致，任何冲突直接抛错；
 *   3. 目标账户必须存在于 ACCOUNTS 且属于发件人授权范围。
 */
function resolveTargetAccountId(parsed, context, config) {
  const ctx = context || {};
  const cfg = config || CONFIG;
  const accounts = cfg.ACCOUNTS || {};
  const senderMap = cfg.SENDER_TO_ACCOUNT || {};
  const hasSender = Boolean(ctx.senderEmail && String(ctx.senderEmail).trim());
  const emailKey = hasSender ? String(ctx.senderEmail).trim().toLowerCase() : "";

  let allowed = null;
  if (hasSender) {
    allowed = getAllowedAccountsForSender(emailKey, cfg);
    if (allowed.length === 0) {
      throw new Error("未授权发件人：" + emailKey);
    }
  }

  const explicitEntries = [];
  const jsonAid =
    parsed && typeof parsed.account_id === "string" && parsed.account_id.trim()
      ? parsed.account_id.trim()
      : null;
  if (jsonAid) explicitEntries.push("json=" + jsonAid);
  const folderAid =
    typeof ctx.folderAccountId === "string" && ctx.folderAccountId.trim()
      ? ctx.folderAccountId.trim()
      : null;
  if (folderAid) explicitEntries.push("folder=" + folderAid);
  const fileAid =
    typeof ctx.filenameAccountId === "string" && ctx.filenameAccountId.trim()
      ? ctx.filenameAccountId.trim()
      : null;
  if (fileAid) explicitEntries.push("file=" + fileAid);
  const subjAid =
    typeof ctx.subjectAccountId === "string" && ctx.subjectAccountId.trim()
      ? ctx.subjectAccountId.trim()
      : null;
  if (subjAid) explicitEntries.push("subject=" + subjAid);

  const uniqueExplicit = new Set([jsonAid, folderAid, fileAid, subjAid].filter(Boolean));
  if (uniqueExplicit.size > 1) {
    throw new Error("多处账户声明冲突（" + explicitEntries.join(", ") + "），已隔离拒收");
  }

  let resolved = uniqueExplicit.size === 1 ? Array.from(uniqueExplicit)[0] : null;
  if (!resolved && hasSender) {
    if (Object.prototype.hasOwnProperty.call(senderMap, emailKey)) {
      resolved = senderMap[emailKey];
    } else if (allowed && allowed.length === 1) {
      resolved = allowed[0];
    }
  }
  if (!resolved) return null;
  if (!Object.prototype.hasOwnProperty.call(accounts, resolved)) {
    throw new Error("未知目标账户：" + resolved);
  }
  if (allowed !== null && allowed.indexOf(resolved) === -1) {
    throw new Error("发件人 " + emailKey + " 无权操作账户 " + resolved);
  }
  return resolved;
}

/**
 * 从 stock_analysis_report_latest.md 提取权威数据交易日。
 */
function extractLatestBriefDate(mdText) {
  if (typeof mdText !== "string") return null;
  const m = _BRIEF_DATE_RE.exec(mdText);
  if (!m) return null;
  return isValidIsoDate(m[1]) ? m[1] : null;
}

/**
 * 仅当 orders_inbox/ 中已存在语义校验通过且与目标账户/赛道/日期一致的纯文本订单时返回 true。
 * 损坏或格式非法的占位文件绝不阻止后续有效订单入箱。
 */
function hasExistingOrderForDate(existingFiles, targetAsOf, accountId, config) {
  if (!Array.isArray(existingFiles) || !isValidIsoDate(targetAsOf)) return false;
  const cfg = config || CONFIG;
  const accounts = cfg.ACCOUNTS || {};
  const expectedTrack = accountId && accounts[accountId] ? accounts[accountId].track : null;
  const target = targetAsOf.trim();

  for (let i = 0; i < existingFiles.length; i++) {
    const entry = existingFiles[i];
    if (!entry || typeof entry.name !== "string") continue;
    const upper = entry.name.toUpperCase();
    if (upper.startsWith("TEMPLATE_") || upper.startsWith("README") || upper.startsWith("EXAMPLE") || upper.startsWith("RECEIPTS_") || upper.startsWith("CLOUD_RECEIPT")) {
      continue;
    }
    if (entry.name.startsWith(".") || !_VALID_PLAIN_EXT_RE.test(entry.name)) {
      continue;
    }
    if (typeof entry.content !== "string" || !entry.content.trim()) {
      continue;
    }
    try {
      const extracted = extractOrderJsonFromText(entry.content);
      const validated = validateOrderPayload(extracted, accounts, expectedTrack);
      if (validated.as_of !== target) continue;
      if (accountId && validated.account_id && validated.account_id !== accountId) continue;
      return true;
    } catch (_err) {
      // 损坏/非法占位文件不视为有效已到账订单
    }
  }
  return false;
}

/**
 * 判断当前北京时间是否处于盘前巡检窗口（默认 08:30–09:20，容忍 nearMinute 漂移）。
 */
function isPreMarketCheckWindow(hour, minute, config) {
  const cfg = config || CONFIG;
  const startParts = String(cfg.PRE_MARKET_WINDOW_START || "08:30").split(":");
  const endParts = String(cfg.PRE_MARKET_WINDOW_END || "09:20").split(":");
  const startMin = Number(startParts[0]) * 60 + Number(startParts[1] || 0);
  const endMin = Number(endParts[0]) * 60 + Number(endParts[1] || 0);
  const curMin = Number(hour) * 60 + Number(minute);
  return curMin >= startMin && curMin <= endMin;
}

/**
 * 单调日期比较：仅当候选日期 >= 当前最新日期时才允许更新 latest 指针。
 */
function isLaterOrEqualDate(candidateIso, currentIso) {
  if (!isValidIsoDate(candidateIso)) return false;
  if (!currentIso || !isValidIsoDate(currentIso)) return true;
  return candidateIso.trim() >= currentIso.trim();
}

/**
 * 幂等更新 cloud_receipts.json 对象（按 as_of 索引；摘要相同保留首次收单记录）。
 */
function upsertCloudReceipt(existingObj, accountId, receipt) {
  const base = (existingObj && typeof existingObj === "object" && !Array.isArray(existingObj))
    ? Object.assign({}, existingObj)
    : {};
  const receipts = (base.receipts && typeof base.receipts === "object" && !Array.isArray(base.receipts))
    ? Object.assign({}, base.receipts)
    : {};
  if (!receipt || !isValidIsoDate(receipt.as_of)) {
    return { changed: false, data: Object.assign(base, { schema_version: 1, account_id: accountId, receipts: receipts }) };
  }
  const key = receipt.as_of.trim();
  const prev = receipts[key];
  if (prev && prev.file_sha256 && receipt.file_sha256 && prev.file_sha256 === receipt.file_sha256) {
    return { changed: false, data: Object.assign(base, { schema_version: 1, account_id: accountId, receipts: receipts }) };
  }
  receipts[key] = Object.assign({}, receipt, { as_of: key, account_id: accountId });
  return {
    changed: true,
    data: {
      schema_version: 1,
      account_id: accountId,
      receipts: receipts,
    },
  };
}

/**
 * 从复盘 Google Doc 文件名解析 REVIEW_YYYYMMDD 约定。
 */
function parseReviewFromFilename(filename) {
  if (typeof filename !== "string") return null;
  const m = _FILENAME_REVIEW_RE.exec(filename.trim());
  if (!m) return null;
  const dateTag = m[1];
  const isoDate = dateTag.slice(0, 4) + "-" + dateTag.slice(4, 6) + "-" + dateTag.slice(6, 8);
  if (!isValidIsoDate(isoDate)) return null;
  return { dateTag: dateTag, isoDate: isoDate };
}

/**
 * 从邮件标题解析 [REVIEW][YYYY-MM-DD] 日期。
 */
function parseReviewFromSubject(subject) {
  if (typeof subject !== "string") return null;
  const m = _SUBJECT_REVIEW_RE.exec(subject);
  if (!m) return null;
  return isValidIsoDate(m[1]) ? m[1] : null;
}

/**
 * 从红队复盘 Markdown 第四节「经验沉淀条目」提取最多 5 条经验条目。
 */
function extractLessonsFromReview(mdText) {
  const clean = sanitizeDocText(mdText || "");
  if (!clean.trim()) return [];
  const headingMatch = /^###\s*四[、.][^\n]*$/m.exec(clean);
  if (!headingMatch) return [];
  const afterStart = headingMatch.index + headingMatch[0].length;
  const rest = clean.slice(afterStart);
  const nextHeading = /^###\s*/m.exec(rest);
  const section = (nextHeading ? rest.slice(0, nextHeading.index) : rest).trim();
  if (!section) return [];

  const lines = section.split("\n");
  const tagged = [];
  const bullets = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    if (/^[-*•]?\s*\[[^\]]+\].+/.test(line)) {
      tagged.push(line.replace(/^[-*•]\s*/, "").trim());
    } else if (/^[-*]\s+.+/.test(line)) {
      bullets.push(line.replace(/^[-*]\s*/, "").trim());
    }
  }
  return (tagged.length > 0 ? tagged : bullets).slice(0, 5);
}

/**
 * 检测复盘报告或邮件标题是否包含正向月度版本升级提案标记（排除“不建议升级版本”等否定句）。
 */
function hasUpgradeProposal(mdText, subject) {
  if (typeof subject === "string" && /\[UPGRADE_PROPOSAL\]/i.test(subject)) {
    return true;
  }
  if (typeof mdText === "string") {
    if (/【月度提案[：:]\s*建议升级】/.test(mdText)) {
      return true;
    }
    const clean = sanitizeDocText(mdText);
    const re = /建议升级版本/g;
    let m;
    while ((m = re.exec(clean)) !== null) {
      const prefix = clean.slice(Math.max(0, m.index - 4), m.index);
      if (/(不|暂不|勿|非|未|无需|严禁)$/.test(prefix)) {
        continue;
      }
      return true;
    }
  }
  return false;
}

/**
 * 幂等追加本周经验沉淀条目至 redteam_lessons_ledger.md（按日期章节去重）。
 */
function appendLessonsToLedger(existingLedgerText, reviewIsoDate, lessons) {
  const existingRaw = typeof existingLedgerText === "string" ? existingLedgerText : "";
  if (!isValidIsoDate(reviewIsoDate) || !Array.isArray(lessons) || lessons.length === 0) {
    return { changed: false, content: existingRaw };
  }
  const existing = sanitizeDocText(existingRaw).trim();
  if (existing.indexOf("## " + reviewIsoDate) !== -1) {
    return { changed: false, content: existing + "\n" };
  }
  const header = "# 模拟盘红队复盘经验台账（自动归档，供月度进化评估）";
  const base = existing || header;
  const blockLines = ["## " + reviewIsoDate];
  for (let i = 0; i < lessons.length; i++) {
    const item = String(lessons[i] || "").trim();
    if (item) blockLines.push("- " + item);
  }
  if (blockLines.length === 1) {
    return { changed: false, content: base + "\n" };
  }
  return {
    changed: true,
    content: base + "\n\n" + blockLines.join("\n") + "\n",
  };
}

// ============================================================================
// GAS 编排层（DriveApp / DocumentApp / GmailApp / MailApp / ScriptApp）
// ============================================================================

/**
 * 定时触发器主入口（正式写入模式）。
 */
function runOrderBridge() {
  return runOrderBridgeInternal({ dryRun: false });
}

/**
 * 演练预览入口：不创建文件、不移动文档、不打 Gmail 标签、不发告警邮件，仅输出日志。
 */
function dryRunPreview() {
  const result = runOrderBridgeInternal({ dryRun: true });
  Logger.log(JSON.stringify(result, null, 2));
  return result;
}

/**
 * 清理旧的 runOrderBridge 触发器并安装北京时间 21:15 / 22:00 / 08:50 三个每日触发器
 * （避开 19:00 Mac 同步与 21:00 Gemini 晚间定时任务预热窗口）。
 */
function setupDailyTriggers() {
  const existing = ScriptApp.getProjectTriggers();
  let removed = 0;
  for (let i = 0; i < existing.length; i++) {
    if (existing[i].getHandlerFunction() === "runOrderBridge") {
      ScriptApp.deleteTrigger(existing[i]);
      removed++;
    }
  }
  const schedules = [
    { hour: 21, minute: 15 },
    { hour: 22, minute: 0 },
    { hour: 8, minute: 50 },
  ];
  for (let j = 0; j < schedules.length; j++) {
    const s = schedules[j];
    ScriptApp.newTrigger("runOrderBridge")
      .timeBased()
      .everyDays(1)
      .inTimezone(CONFIG.TIMEZONE)
      .atHour(s.hour)
      .nearMinute(s.minute)
      .create();
  }
  Logger.log(
    "触发器已重置：删除旧触发器 " +
      removed +
      " 个，新增 " +
      schedules.length +
      " 个（Asia/Shanghai 21:15 / 22:00 / 08:50）"
  );
}

function _getRootFolder() {
  if (CONFIG.ROOT_FOLDER_ID && CONFIG.ROOT_FOLDER_ID.trim()) {
    return DriveApp.getFolderById(CONFIG.ROOT_FOLDER_ID.trim());
  }
  const it = DriveApp.getFoldersByName(CONFIG.ROOT_FOLDER_NAME);
  if (!it.hasNext()) {
    throw new Error("未在 Google Drive 中找到根目录：" + CONFIG.ROOT_FOLDER_NAME);
  }
  const first = it.next();
  if (it.hasNext()) {
    Logger.log(
      "警告：发现多个名为 " +
        CONFIG.ROOT_FOLDER_NAME +
        " 的目录，当前使用第一个 (" +
        first.getId() +
        ")；建议填写 CONFIG.ROOT_FOLDER_ID 精确锁定。"
    );
  }
  return first;
}

function _getChildFolder(parent, name, createIfMissing) {
  const it = parent.getFoldersByName(name);
  if (it.hasNext()) return it.next();
  if (createIfMissing) return parent.createFolder(name);
  return null;
}

function _getOrCreateLabel(name) {
  let label = GmailApp.getUserLabelByName(name);
  if (!label) {
    label = GmailApp.createLabel(name);
  }
  return label;
}

function _computeSha256Hex(text) {
  const bytes = Utilities.computeDigest(
    Utilities.DigestAlgorithm.SHA_256,
    String(text || ""),
    Utilities.Charset.UTF_8
  );
  const out = [];
  for (let i = 0; i < bytes.length; i++) {
    const v = bytes[i] < 0 ? bytes[i] + 256 : bytes[i];
    out.push((v < 16 ? "0" : "") + v.toString(16));
  }
  return out.join("");
}

function _getProcessedMsgIds(propKey) {
  const map = {};
  try {
    const raw = PropertiesService.getScriptProperties().getProperty(propKey);
    if (!raw) return map;
    const arr = JSON.parse(raw);
    if (Array.isArray(arr)) {
      for (let i = 0; i < arr.length; i++) {
        map[String(arr[i])] = true;
      }
    }
  } catch (_err) {
    // 忽略损坏的历史属性，避免阻塞主流程
  }
  return map;
}

function _saveProcessedMsgIds(propKey, idMap, dryRun) {
  if (dryRun) return;
  try {
    const keys = Object.keys(idMap);
    const trimmed = keys.length > 200 ? keys.slice(keys.length - 200) : keys;
    PropertiesService.getScriptProperties().setProperty(propKey, JSON.stringify(trimmed));
  } catch (_err) {
    Logger.log("警告：保存已处理消息 ID 失败 (" + propKey + ")");
  }
}

function _readJsonFile(folder, filename) {
  const it = folder.getFilesByName(filename);
  while (it.hasNext()) {
    const f = it.next();
    if (f.getMimeType() === MimeType.GOOGLE_DOCS || f.getMimeType() === MimeType.GOOGLE_SHEETS) {
      continue;
    }
    try {
      const parsed = JSON.parse(f.getBlob().getDataAsString("UTF-8"));
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_err) {
      return null;
    }
  }
  return null;
}

function _recordCloudReceipt(accountFolder, aid, receipt, dryRun) {
  if (!accountFolder) return false;
  const existing = _readJsonFile(accountFolder, "cloud_receipts.json");
  const updated = upsertCloudReceipt(existing, aid, receipt);
  if (!updated.changed) return false;
  _upsertTextFile(
    accountFolder,
    "cloud_receipts.json",
    JSON.stringify(updated.data, null, 2) + "\n",
    dryRun
  );
  return true;
}

function _listExistingPlainFiles(inboxFolder) {
  const files = [];
  const it = inboxFolder.getFiles();
  while (it.hasNext()) {
    const f = it.next();
    if (f.getMimeType() === MimeType.GOOGLE_DOCS || f.getMimeType() === MimeType.GOOGLE_SHEETS) {
      continue;
    }
    const name = f.getName();
    if (name.startsWith(".") || !_VALID_PLAIN_EXT_RE.test(name)) continue;
    const upper = name.toUpperCase();
    if (
      upper.startsWith("TEMPLATE_") ||
      upper.startsWith("README") ||
      upper.startsWith("EXAMPLE") ||
      upper.startsWith("RECEIPTS_") ||
      upper.startsWith("CLOUD_RECEIPT")
    ) {
      continue;
    }
    let content = "";
    let mtimeIso = "";
    try {
      content = f.getBlob().getDataAsString("UTF-8");
      mtimeIso = Utilities.formatDate(f.getLastUpdated(), CONFIG.TIMEZONE, "yyyy-MM-dd HH:mm:ss");
    } catch (_err) {
      content = "";
    }
    files.push({ name: name, content: content, mtimeShanghai: mtimeIso });
  }
  return files;
}

function _writeOrderJsonIfAbsent(accountFolder, inboxFolder, existingFiles, aid, payload, sourceDesc, dryRun) {
  const targetAsOf = payload.as_of;
  const filename = "order_" + targetAsOf.replace(/-/g, "") + ".json";
  if (hasExistingOrderForDate(existingFiles, targetAsOf, aid, CONFIG)) {
    return { written: false, reason: "already_exists", filename: filename };
  }
  const body = JSON.stringify(payload, null, 2) + "\n";
  const sha = _computeSha256Hex(body);
  const receivedAt = Utilities.formatDate(new Date(), CONFIG.TIMEZONE, "yyyy-MM-dd HH:mm:ss");
  if (!dryRun) {
    inboxFolder.createFile(filename, body, MimeType.PLAIN_TEXT);
  }
  _recordCloudReceipt(
    accountFolder,
    aid,
    {
      as_of: targetAsOf,
      filename: filename,
      file_sha256: sha,
      received_at: receivedAt,
      source: sourceDesc,
    },
    dryRun
  );
  existingFiles.push({ name: filename, content: body, mtimeShanghai: receivedAt });
  Logger.log(
    (dryRun ? "[DRY-RUN] 将写入 " : "[已写入] ") +
      filename +
      "（来源：" +
      sourceDesc +
      "）"
  );
  return { written: true, reason: "created", filename: filename };
}

function _getShanghaiClock() {
  const now = new Date();
  const dateStr = Utilities.formatDate(now, CONFIG.TIMEZONE, "yyyy-MM-dd");
  const hourStr = Utilities.formatDate(now, CONFIG.TIMEZONE, "HH");
  const minStr = Utilities.formatDate(now, CONFIG.TIMEZONE, "mm");
  const dowStr = Utilities.formatDate(now, CONFIG.TIMEZONE, "u"); // 1=Mon .. 7=Sun
  return {
    dateStr: dateStr,
    hour: Number(hourStr),
    minute: Number(minStr),
    isoDayOfWeek: Number(dowStr),
  };
}

function _processGdocFile(file, context, accountFolder, inboxFolder, existingFiles, alerts, summary, dryRun) {
  const name = file.getName();
  const processedFolderName = "processed_gdocs";
  const failedFolderName = "failed_gdocs";
  try {
    const rawText = DocumentApp.openById(file.getId()).getBody().getText();
    const extracted = extractOrderJsonFromText(rawText);
    const hintAid = context.folderAccountId || context.filenameAccountId || extracted.account_id || null;
    const expectedTrack = hintAid && CONFIG.ACCOUNTS[hintAid] ? CONFIG.ACCOUNTS[hintAid].track : null;
    const validated = validateOrderPayload(extracted, CONFIG.ACCOUNTS, expectedTrack);
    const resolvedAid = resolveTargetAccountId(validated, context, CONFIG);
    if (!resolvedAid) {
      throw new Error("无法解析目标账户 ID：" + name);
    }
    if (!validated.account_id) {
      validated.account_id = resolvedAid;
    }
    if (validated.track && CONFIG.ACCOUNTS[resolvedAid] && validated.track !== CONFIG.ACCOUNTS[resolvedAid].track) {
      throw new Error(
        "track 与账户 " + resolvedAid + " 赛道不一致：" + validated.track + " != " + CONFIG.ACCOUNTS[resolvedAid].track
      );
    }
    if (!validated.track && CONFIG.ACCOUNTS[resolvedAid]) {
      validated.track = CONFIG.ACCOUNTS[resolvedAid].track;
    }
    const targetFolder = accountFolder;
    const targetInbox = inboxFolder;
    const res = _writeOrderJsonIfAbsent(
      targetFolder,
      targetInbox,
      existingFiles,
      resolvedAid,
      validated,
      "gdoc:" + name,
      dryRun
    );
    if (res.written) {
      summary.written.push(resolvedAid + "/" + res.filename);
    } else {
      summary.skipped.push(resolvedAid + "/" + res.filename + " (" + res.reason + ")");
    }
    if (!dryRun) {
      const processedDir = _getChildFolder(targetFolder, processedFolderName, true);
      file.moveTo(processedDir);
    }
  } catch (err) {
    const msg = "Google Doc 处理失败 [" + name + "]：" + (err && err.message ? err.message : String(err));
    alerts.push(msg);
    summary.errors.push(msg);
    Logger.log(msg);
    if (!dryRun && accountFolder) {
      const failedDir = _getChildFolder(accountFolder, failedFolderName, true);
      file.moveTo(failedDir);
    }
  }
}

function checkMissingDailyOrders(rootFolder, accountStateMap, dryRun) {
  const clock = _getShanghaiClock();
  const isWeekday = clock.isoDayOfWeek >= 1 && clock.isoDayOfWeek <= 5;
  if (!isWeekday || !isPreMarketCheckWindow(clock.hour, clock.minute, CONFIG)) {
    return [];
  }
  const dedupKey = "premarket_alert_date";
  if (!dryRun) {
    try {
      if (PropertiesService.getScriptProperties().getProperty(dedupKey) === clock.dateStr) {
        return [];
      }
    } catch (_err) {
      // 读取失败则继续巡检
    }
  }
  const it = rootFolder.getFilesByName("stock_analysis_report_latest.md");
  if (!it.hasNext()) {
    return ["盘前巡检：未找到 stock_analysis_report_latest.md，无法核查日线缺单"];
  }
  const briefFile = it.next();
  const ageDays = (Date.now() - briefFile.getLastUpdated().getTime()) / (24 * 3600 * 1000);
  if (ageDays > 4) {
    return [
      "盘前巡检告警：stock_analysis_report_latest.md 已超过 " +
        ageDays.toFixed(1) +
        " 天未更新，请检查本机日线数据同步链路是否停摆！",
    ];
  }
  const briefText = briefFile.getBlob().getDataAsString("UTF-8");
  const latestBriefDate = extractLatestBriefDate(briefText);
  if (!latestBriefDate) {
    return ["盘前巡检告警：无法从 stock_analysis_report_latest.md 解析数据交易日，请检查底稿格式"];
  }
  if (latestBriefDate >= clock.dateStr) {
    return [];
  }
  const missing = [];
  const aids = Object.keys(CONFIG.ACCOUNTS);
  for (let i = 0; i < aids.length; i++) {
    const aid = aids[i];
    if (!CONFIG.ACCOUNTS[aid].dailyRequired) continue;
    const state = accountStateMap[aid];
    if (!state) {
      missing.push("盘前缺单提醒：未找到账户目录 " + aid);
      continue;
    }
    if (!hasExistingOrderForDate(state.existingFiles, latestBriefDate, aid, CONFIG)) {
      missing.push(
        "盘前缺单提醒：账户 " +
          aid +
          " 尚未收到底稿日 " +
          latestBriefDate +
          " 的有效交易指令（" +
          (dryRun ? "DRY-RUN" : "请于 09:25 前补投") +
          "）"
      );
    }
  }
  if (missing.length > 0 && !dryRun) {
    try {
      PropertiesService.getScriptProperties().setProperty(dedupKey, clock.dateStr);
    } catch (_err) {
      // 忽略写入失败
    }
  }
  return missing;
}

function _loadRuntimeConfig() {
  let effEmail = "";
  try {
    effEmail = Session.getEffectiveUser().getEmail() || "";
  } catch (_err) {
    effEmail = "";
  }
  let propsJson = "";
  try {
    propsJson = PropertiesService.getScriptProperties().getProperty("BRIDGE_SENDER_CONFIG_JSON") || "";
  } catch (_err) {
    propsJson = "";
  }
  return resolveRuntimeAuthConfig(CONFIG, effEmail, propsJson);
}

function runOrderBridgeInternal(options) {
  const dryRun = Boolean(options && options.dryRun);
  const runtimeCfg = _loadRuntimeConfig();
  const alerts = [];
  const summary = {
    dryRun: dryRun,
    timestamp: Utilities.formatDate(new Date(), CONFIG.TIMEZONE, "yyyy-MM-dd HH:mm:ss"),
    written: [],
    skipped: [],
    errors: [],
    missingAlerts: [],
    reviewsArchived: [],
    upgradeProposals: [],
  };

  let lock = null;
  if (!dryRun) {
    lock = LockService.getScriptLock();
    if (!lock.tryLock(30000)) {
      summary.skipped.push("lock_busy");
      Logger.log("跳过本次执行：另一实例正在运行（LockService 忙）");
      return summary;
    }
  }

  try {
    const rootFolder = _getRootFolder();
    let accountsRoot = rootFolder;
    for (let i = 0; i < CONFIG.PAPER_SUBPATH.length; i++) {
      const next = _getChildFolder(accountsRoot, CONFIG.PAPER_SUBPATH[i], false);
      if (!next) {
        throw new Error("未找到模拟盘账户路径：" + CONFIG.PAPER_SUBPATH.join("/"));
      }
      accountsRoot = next;
    }

    // 预加载所有已配置账户目录与收件箱纯文本快照（通道 A：纯文本直通，绝不改动 mtime，仅补录缺失收据）
    const accountStateMap = {};
    const accountIds = Object.keys(CONFIG.ACCOUNTS);
    for (let a = 0; a < accountIds.length; a++) {
      const aid = accountIds[a];
      const accFolder = _getChildFolder(accountsRoot, aid, false);
      if (!accFolder) continue;
      const inboxFolder = _getChildFolder(accFolder, "orders_inbox", !dryRun);
      if (!inboxFolder) continue;
      const existingFiles = _listExistingPlainFiles(inboxFolder);
      accountStateMap[aid] = {
        accountFolder: accFolder,
        inboxFolder: inboxFolder,
        existingFiles: existingFiles,
      };
      // 通道 A 收据补录：若已有合法订单文件但缺 cloud_receipts.json 记录，按首次发现的 mtime 绑定摘要
      const expectedTrack = CONFIG.ACCOUNTS[aid].track;
      const existingReceiptObj = _readJsonFile(accFolder, "cloud_receipts.json");
      const receiptMap = (existingReceiptObj && existingReceiptObj.receipts && typeof existingReceiptObj.receipts === "object")
        ? existingReceiptObj.receipts
        : {};
      for (let ef = 0; ef < existingFiles.length; ef++) {
        const entry = existingFiles[ef];
        if (!entry || !entry.content || !entry.content.trim()) continue;
        try {
          const ext = extractOrderJsonFromText(entry.content);
          const val = validateOrderPayload(ext, CONFIG.ACCOUNTS, expectedTrack);
          if (val.account_id && val.account_id !== aid) continue;
          if (!receiptMap[val.as_of]) {
            _recordCloudReceipt(
              accFolder,
              aid,
              {
                as_of: val.as_of,
                filename: entry.name,
                file_sha256: _computeSha256Hex(entry.content),
                received_at: entry.mtimeShanghai || summary.timestamp,
                source: "direct:" + entry.name,
              },
              dryRun
            );
            receiptMap[val.as_of] = true;
          }
        } catch (_err) {
          // 忽略非合法/损坏文件（不为其出具云端收据）
        }
      }
    }

    // 通道 B1：各账户 orders_inbox/ 内的 Google Doc
    for (let a = 0; a < accountIds.length; a++) {
      const aid = accountIds[a];
      const state = accountStateMap[aid];
      if (!state) continue;
      const gdocs = [];
      const fit = state.inboxFolder.getFiles();
      while (fit.hasNext()) {
        const f = fit.next();
        if (f.getMimeType() === MimeType.GOOGLE_DOCS) {
          gdocs.push(f);
        }
      }
      for (let g = 0; g < gdocs.length; g++) {
        const meta = parseAccountFromFilename(gdocs[g].getName());
        _processGdocFile(
          gdocs[g],
          {
            folderAccountId: aid,
            filenameAccountId: meta ? meta.accountId : null,
          },
          state.accountFolder,
          state.inboxFolder,
          state.existingFiles,
          alerts,
          summary,
          dryRun
        );
      }
    }

    // 通道 B2：stock_data_reports/ 根目录及 My Drive 根目录中严格匹配 ORDER_<account_id>_YYYYMMDD 的 Google Doc
    const rootSearchFolders = [rootFolder, DriveApp.getRootFolder()];
    const seenDocIds = {};
    for (let r = 0; r < rootSearchFolders.length; r++) {
      const folder = rootSearchFolders[r];
      const fit = folder.getFilesByType(MimeType.GOOGLE_DOCS);
      while (fit.hasNext()) {
        const f = fit.next();
        const fid = f.getId();
        if (seenDocIds[fid]) continue;
        const meta = parseAccountFromFilename(f.getName());
        if (!meta || !Object.prototype.hasOwnProperty.call(CONFIG.ACCOUNTS, meta.accountId)) {
          continue;
        }
        seenDocIds[fid] = true;
        const state = accountStateMap[meta.accountId];
        if (!state) continue;
        _processGdocFile(
          f,
          {
            filenameAccountId: meta.accountId,
          },
          state.accountFolder,
          state.inboxFolder,
          state.existingFiles,
          alerts,
          summary,
          dryRun
        );
      }
    }

    // 通道 C：Gmail 定时任务邮件（逐封处理全线程，消息 ID 去重，严禁仅看最后一条或单次 break）
    const processedLabel = dryRun ? null : _getOrCreateLabel(runtimeCfg.PROCESSED_GMAIL_LABEL);
    const errorLabel = dryRun ? null : _getOrCreateLabel(runtimeCfg.ERROR_GMAIL_LABEL);
    const orderMsgPropKey = "processed_order_msg_ids";
    const processedOrderMsgs = _getProcessedMsgIds(orderMsgPropKey);
    let orderMsgDirty = false;
    const runtimeOrderSenders = _uniqueEmails(
      (runtimeCfg.ADMIN_EMAILS || [])
        .concat(Object.keys(runtimeCfg.ALLOWED_SENDERS || {}))
        .concat(Object.keys(runtimeCfg.SENDER_TO_ACCOUNT || {}))
    );
    const orderQuery = buildScopedGmailQuery(
      runtimeCfg.GMAIL_SEARCH_QUERY,
      runtimeOrderSenders,
      runtimeCfg.ERROR_GMAIL_LABEL
    );
    const threads = GmailApp.search(orderQuery, 0, 50);
    for (let t = 0; t < threads.length; t++) {
      const thread = threads[t];
      const messages = thread.getMessages();
      let threadHandledCount = 0;
      let threadFailedCount = 0;
      let threadUnprocessedRemaining = 0;
      for (let m = 0; m < messages.length; m++) {
        const msg = messages[m];
        const msgId = msg.getId();
        if (processedOrderMsgs[msgId]) continue;

        const subject = msg.getSubject() || "";
        const hasOrderTag = hasLiteralOrderTag(subject);
        const subjectAid = parseAccountFromSubject(subject);
        const senderEmail = extractEmailAddress(msg.getFrom() || "");
        const bodyText = msg.getPlainBody() || "";

        let extracted;
        try {
          extracted = extractOrderJsonFromText(bodyText);
        } catch (err) {
          if (hasOrderTag) {
            const eMsg = "Gmail 订单解析失败 [" + subject + "]：" + (err && err.message ? err.message : String(err));
            alerts.push(eMsg);
            summary.errors.push(eMsg);
            threadFailedCount++;
            processedOrderMsgs[msgId] = true;
            orderMsgDirty = true;
          }
          continue;
        }

        let validated;
        let resolvedAid;
        try {
          const hintAid = extracted.account_id || subjectAid || null;
          const expectedTrack = hintAid && runtimeCfg.ACCOUNTS[hintAid] ? runtimeCfg.ACCOUNTS[hintAid].track : null;
          validated = validateOrderPayload(extracted, runtimeCfg.ACCOUNTS, expectedTrack);
          resolvedAid = resolveTargetAccountId(
            validated,
            { subjectAccountId: subjectAid, senderEmail: senderEmail },
            runtimeCfg
          );
        } catch (err) {
          const eMsg = "Gmail 订单校验失败 [" + subject + "]：" + (err && err.message ? err.message : String(err));
          alerts.push(eMsg);
          summary.errors.push(eMsg);
          threadFailedCount++;
          processedOrderMsgs[msgId] = true;
          orderMsgDirty = true;
          continue;
        }

        if (!resolvedAid) {
          if (hasOrderTag) {
            const eMsg = "Gmail 订单无法定位账户 [" + subject + "]（发件人：" + senderEmail + "）";
            alerts.push(eMsg);
            summary.errors.push(eMsg);
            threadFailedCount++;
            processedOrderMsgs[msgId] = true;
            orderMsgDirty = true;
          }
          continue;
        }

        const state = accountStateMap[resolvedAid];
        if (!state) {
          const eMsg = "Gmail 订单目标账户目录缺失：" + resolvedAid;
          alerts.push(eMsg);
          summary.errors.push(eMsg);
          threadFailedCount++;
          threadUnprocessedRemaining++;
          continue;
        }
        if (!validated.account_id) {
          validated.account_id = resolvedAid;
        }
        if (validated.track && CONFIG.ACCOUNTS[resolvedAid] && validated.track !== CONFIG.ACCOUNTS[resolvedAid].track) {
          const eMsg =
            "Gmail 订单校验失败 [" +
            subject +
            "]：track 与账户 " +
            resolvedAid +
            " 赛道不一致（" +
            validated.track +
            " != " +
            CONFIG.ACCOUNTS[resolvedAid].track +
            "）";
          alerts.push(eMsg);
          summary.errors.push(eMsg);
          threadFailedCount++;
          processedOrderMsgs[msgId] = true;
          orderMsgDirty = true;
          continue;
        }
        if (!validated.track && CONFIG.ACCOUNTS[resolvedAid]) {
          validated.track = CONFIG.ACCOUNTS[resolvedAid].track;
        }
        const res = _writeOrderJsonIfAbsent(
          state.accountFolder,
          state.inboxFolder,
          state.existingFiles,
          resolvedAid,
          validated,
          "gmail:" + subject,
          dryRun
        );
        if (res.written) {
          summary.written.push(resolvedAid + "/" + res.filename);
        } else {
          summary.skipped.push(resolvedAid + "/" + res.filename + " (" + res.reason + ")");
        }
        processedOrderMsgs[msgId] = true;
        orderMsgDirty = true;
        threadHandledCount++;
      }

      if (!dryRun) {
        if (threadUnprocessedRemaining === 0 && threadHandledCount > 0 && threadFailedCount === 0) {
          thread.addLabel(processedLabel);
        } else if (threadFailedCount > 0) {
          thread.addLabel(errorLabel);
        }
      }
    }
    if (orderMsgDirty) {
      _saveProcessedMsgIds(orderMsgPropKey, processedOrderMsgs, dryRun);
    }

    // 通道 D：红队周度复盘报告自动归档与经验台账沉淀（原生 .md + Drive Google Doc + Gmail [REVIEW]）
    _runReviewBridge(rootFolder, alerts, summary, dryRun, runtimeCfg);

    // 盘前缺单巡检（北京时间工作日 08:30–09:20 触发，每日去重告警）
    const missingAlerts = checkMissingDailyOrders(rootFolder, accountStateMap, dryRun);
    if (missingAlerts.length > 0) {
      summary.missingAlerts = missingAlerts;
      for (let k = 0; k < missingAlerts.length; k++) {
        alerts.push(missingAlerts[k]);
      }
    }

    // 统一发送单封汇总告警邮件（正常且无缺单时完全静默）
    if (alerts.length > 0 && !dryRun) {
      const recipient = _getAlertRecipient();
      if (recipient) {
        const mailSubject = "[模拟盘订单桥接告警] " + summary.timestamp + "（" + alerts.length + " 条）";
        const mailBody = alerts.join("\n") + "\n\n本次已写入：" + (summary.written.join(", ") || "无");
        MailApp.sendEmail(recipient, mailSubject, mailBody);
      }
    }

    return summary;
  } finally {
    if (lock) {
      try {
        lock.releaseLock();
      } catch (_err) {
        // 忽略释放锁异常
      }
    }
  }
}

function _getAlertRecipient() {
  if (CONFIG.ADMIN_ALERT_EMAIL && CONFIG.ADMIN_ALERT_EMAIL.trim()) {
    return CONFIG.ADMIN_ALERT_EMAIL.trim();
  }
  return Session.getEffectiveUser().getEmail();
}

function _getReviewsFolder(rootFolder, createIfMissing) {
  let cur = rootFolder;
  for (let i = 0; i < CONFIG.REVIEWS_SUBPATH.length; i++) {
    const next = _getChildFolder(cur, CONFIG.REVIEWS_SUBPATH[i], createIfMissing);
    if (!next) return null;
    cur = next;
  }
  return cur;
}

function _upsertTextFile(folder, filename, content, dryRun) {
  const it = folder.getFilesByName(filename);
  while (it.hasNext()) {
    const f = it.next();
    if (f.getMimeType() === MimeType.GOOGLE_DOCS || f.getMimeType() === MimeType.GOOGLE_SHEETS) {
      continue;
    }
    if (!dryRun) {
      f.setContent(content);
    }
    return { created: false, file: f };
  }
  if (!dryRun) {
    const created = folder.createFile(filename, content, MimeType.PLAIN_TEXT);
    return { created: true, file: created };
  }
  return { created: true, file: null };
}

function _archiveReviewReport(reviewsFolder, isoDate, rawText, subject, sourceDesc, summary, dryRun) {
  if (!isValidIsoDate(isoDate)) {
    throw new Error("非法复盘日期：" + String(isoDate));
  }
  const cleanText = sanitizeDocText(rawText || "").replace(/[\uec02\uec03]/g, "").trim();
  if (!cleanText) {
    throw new Error("复盘报告正文为空");
  }
  const body = cleanText + "\n";
  const dateTag = isoDate.replace(/-/g, "");
  const datedFilename = "redteam_" + dateTag + ".md";

  let datedExists = false;
  const exIt = reviewsFolder.getFilesByName(datedFilename);
  while (exIt.hasNext()) {
    const ef = exIt.next();
    if (ef.getMimeType() !== MimeType.GOOGLE_DOCS && ef.getMimeType() !== MimeType.GOOGLE_SHEETS) {
      datedExists = true;
      break;
    }
  }
  if (!datedExists) {
    if (!dryRun) {
      reviewsFolder.createFile(datedFilename, body, MimeType.PLAIN_TEXT);
    }
    summary.reviewsArchived.push(datedFilename);
    Logger.log(
      (dryRun ? "[DRY-RUN] 将归档复盘 " : "[已归档复盘] ") +
        datedFilename +
        "（来源：" +
        sourceDesc +
        "）"
    );
  }
  const latestDatePropKey = "redteam_latest_date";
  let curLatestDate = "";
  try {
    curLatestDate = PropertiesService.getScriptProperties().getProperty(latestDatePropKey) || "";
  } catch (_err) {
    curLatestDate = "";
  }
  if (isLaterOrEqualDate(isoDate, curLatestDate)) {
    _upsertTextFile(reviewsFolder, "redteam_latest.md", body, dryRun);
    if (!dryRun) {
      try {
        PropertiesService.getScriptProperties().setProperty(latestDatePropKey, isoDate);
      } catch (_err) {
        // 忽略属性写入失败
      }
    }
  } else {
    Logger.log("跳过覆盖 redteam_latest.md：历史补归档 " + isoDate + " 早于当前最新 " + curLatestDate);
  }

  const lessons = extractLessonsFromReview(cleanText);
  if (lessons.length > 0) {
    let existingLedger = "";
    const ledIt = reviewsFolder.getFilesByName("redteam_lessons_ledger.md");
    while (ledIt.hasNext()) {
      const lf = ledIt.next();
      if (lf.getMimeType() !== MimeType.GOOGLE_DOCS && lf.getMimeType() !== MimeType.GOOGLE_SHEETS) {
        existingLedger = lf.getBlob().getDataAsString("UTF-8");
        break;
      }
    }
    const updated = appendLessonsToLedger(existingLedger, isoDate, lessons);
    if (updated.changed) {
      _upsertTextFile(reviewsFolder, "redteam_lessons_ledger.md", updated.content, dryRun);
      Logger.log(
        (dryRun ? "[DRY-RUN] 将追加经验台账 " : "[已追加经验台账] ") +
          isoDate +
          "（" +
          lessons.length +
          " 条）"
      );
    }
  }

  if (hasUpgradeProposal(cleanText, subject)) {
    const monthKey = "upgrade_proposal_sent_" + isoDate.slice(0, 7);
    let alreadySent = false;
    try {
      alreadySent = PropertiesService.getScriptProperties().getProperty(monthKey) === "1";
    } catch (_err) {
      alreadySent = false;
    }
    if (!alreadySent) {
      summary.upgradeProposals.push(isoDate + " (" + sourceDesc + ")");
      if (!dryRun) {
        const recipient = _getAlertRecipient();
        if (recipient) {
          const pSubject = "[模拟盘月度升级提案] " + isoDate + "（待你拍板）";
          const pBody =
            "系统在最新红队复盘中检测到【月度升级提案】，未自动修改任何现行交易提示词。\n" +
            "来源：" + sourceDesc + "\n" +
            "已归档至 Google Drive：paper_trading/reviews/" + datedFilename + "\n\n" +
            "若你认可升级，请在 Antigravity 中说「按本月提案升级 Skill 版本」。\n\n" +
            "—— 报告摘要 ——\n" +
            cleanText.slice(0, 3000);
          MailApp.sendEmail(recipient, pSubject, pBody);
          try {
            PropertiesService.getScriptProperties().setProperty(monthKey, "1");
          } catch (_err) {
            // 忽略属性写入失败
          }
        }
      }
    }
  }
}

function _runReviewBridge(rootFolder, alerts, summary, dryRun, runtimeCfgOpt) {
  const runtimeCfg = runtimeCfgOpt || _loadRuntimeConfig();
  const reviewsFolder = _getReviewsFolder(rootFolder, !dryRun);
  if (!reviewsFolder) return;

  // 复盘通道 A：扫描 reviews/ 下原生 redteam_YYYYMMDD.md 文件（补录经验台账、单调更新 latest 与月度提案）
  const nativeRe = /^redteam_(\d{4})(\d{2})(\d{2})\.md$/i;
  let existingLedgerText = "";
  const ledCheckIt = reviewsFolder.getFilesByName("redteam_lessons_ledger.md");
  while (ledCheckIt.hasNext()) {
    const lf = ledCheckIt.next();
    if (lf.getMimeType() !== MimeType.GOOGLE_DOCS && lf.getMimeType() !== MimeType.GOOGLE_SHEETS) {
      existingLedgerText = lf.getBlob().getDataAsString("UTF-8");
      break;
    }
  }
  let curLatestDate = "";
  try {
    curLatestDate = PropertiesService.getScriptProperties().getProperty("redteam_latest_date") || "";
  } catch (_err) {
    curLatestDate = "";
  }
  const nIt = reviewsFolder.getFiles();
  while (nIt.hasNext()) {
    const nf = nIt.next();
    if (nf.getMimeType() === MimeType.GOOGLE_DOCS || nf.getMimeType() === MimeType.GOOGLE_SHEETS) {
      continue;
    }
    const nm = nativeRe.exec(nf.getName());
    if (!nm) continue;
    const nIso = nm[1] + "-" + nm[2] + "-" + nm[3];
    if (!isValidIsoDate(nIso)) continue;
    const needsLedger = existingLedgerText.indexOf("## " + nIso) === -1;
    const needsLatest = !curLatestDate || nIso > curLatestDate;
    if (!needsLedger && !needsLatest) continue;
    try {
      const rawText = nf.getBlob().getDataAsString("UTF-8");
      _archiveReviewReport(
        reviewsFolder,
        nIso,
        rawText,
        nf.getName(),
        "md:" + nf.getName(),
        summary,
        dryRun
      );
      if (isLaterOrEqualDate(nIso, curLatestDate)) curLatestDate = nIso;
      existingLedgerText += "\n## " + nIso + "\n";
    } catch (err) {
      const msg = "原生复盘文件处理失败 [" + nf.getName() + "]：" + (err && err.message ? err.message : String(err));
      alerts.push(msg);
      summary.errors.push(msg);
      Logger.log(msg);
    }
  }

  // 复盘通道 B：reviews/、stock_data_reports/ 根目录及 My Drive 根目录中的 REVIEW_YYYYMMDD* Google Doc
  const searchFolders = [reviewsFolder, rootFolder, DriveApp.getRootFolder()];
  const seenDocIds = {};
  for (let r = 0; r < searchFolders.length; r++) {
    const fit = searchFolders[r].getFilesByType(MimeType.GOOGLE_DOCS);
    while (fit.hasNext()) {
      const f = fit.next();
      const fid = f.getId();
      if (seenDocIds[fid]) continue;
      const meta = parseReviewFromFilename(f.getName());
      if (!meta) continue;
      seenDocIds[fid] = true;
      try {
        const rawText = DocumentApp.openById(fid).getBody().getText();
        _archiveReviewReport(
          reviewsFolder,
          meta.isoDate,
          rawText,
          f.getName(),
          "gdoc:" + f.getName(),
          summary,
          dryRun
        );
        if (!dryRun) {
          const procDir = _getChildFolder(reviewsFolder, "processed_gdocs", true);
          f.moveTo(procDir);
        }
      } catch (err) {
        const msg = "复盘 Google Doc 处理失败 [" + f.getName() + "]：" + (err && err.message ? err.message : String(err));
        alerts.push(msg);
        summary.errors.push(msg);
        Logger.log(msg);
        if (!dryRun) {
          const failDir = _getChildFolder(reviewsFolder, "failed_gdocs", true);
          f.moveTo(failDir);
        }
      }
    }
  }

  // 复盘通道 C：Gmail [REVIEW] 邮件自动归档与台账沉淀（仅允许管理员白名单 + 全线程消息 ID 去重）
  const allowedReviewSet = {};
  const revSenders =
    Array.isArray(runtimeCfg.ALLOWED_REVIEW_SENDERS) && runtimeCfg.ALLOWED_REVIEW_SENDERS.length > 0
      ? runtimeCfg.ALLOWED_REVIEW_SENDERS
      : (runtimeCfg.ADMIN_EMAILS || []);
  const runtimeReviewSenders = _uniqueEmails(revSenders);
  for (let s = 0; s < runtimeReviewSenders.length; s++) {
    allowedReviewSet[runtimeReviewSenders[s]] = true;
  }
  const processedRevLabel = dryRun ? null : _getOrCreateLabel(runtimeCfg.PROCESSED_REVIEW_GMAIL_LABEL);
  const errorRevLabel = dryRun ? null : _getOrCreateLabel(runtimeCfg.ERROR_REVIEW_GMAIL_LABEL);
  const revMsgPropKey = "processed_review_msg_ids";
  const processedRevMsgs = _getProcessedMsgIds(revMsgPropKey);
  let revMsgDirty = false;
  const revQuery = buildScopedGmailQuery(
    runtimeCfg.REVIEW_GMAIL_SEARCH_QUERY,
    runtimeReviewSenders,
    runtimeCfg.ERROR_REVIEW_GMAIL_LABEL
  );
  const threads = GmailApp.search(revQuery, 0, 20);
  for (let t = 0; t < threads.length; t++) {
    const thread = threads[t];
    const messages = thread.getMessages();
    let handledCount = 0;
    let failedCount = 0;
    for (let m = 0; m < messages.length; m++) {
      const msg = messages[m];
      const msgId = msg.getId();
      if (processedRevMsgs[msgId]) continue;
      // Gmail 搜索会忽略方括号，必须在校验发件人白名单之前先严格验证标题字面量 [REVIEW]
      const subject = msg.getSubject() || "";
      if (!hasLiteralReviewTag(subject)) continue;
      const bodyText = msg.getPlainBody() || "";
      if (!bodyText.trim()) continue;
      const senderEmail = extractEmailAddress(msg.getFrom() || "");
      if (!senderEmail || !allowedReviewSet[senderEmail]) {
        const eMsg = "Gmail 复盘发件人未授权 [" + subject + "]（" + (senderEmail || "未知") + "），已拒收";
        alerts.push(eMsg);
        summary.errors.push(eMsg);
        failedCount++;
        processedRevMsgs[msgId] = true;
        revMsgDirty = true;
        continue;
      }
      const isoDate =
        parseReviewFromSubject(subject) ||
        Utilities.formatDate(msg.getDate(), CONFIG.TIMEZONE, "yyyy-MM-dd");
      try {
        _archiveReviewReport(
          reviewsFolder,
          isoDate,
          bodyText,
          subject,
          "gmail:" + subject,
          summary,
          dryRun
        );
        handledCount++;
      } catch (err) {
        const eMsg = "Gmail 复盘归档失败 [" + subject + "]：" + (err && err.message ? err.message : String(err));
        alerts.push(eMsg);
        summary.errors.push(eMsg);
        failedCount++;
      }
      processedRevMsgs[msgId] = true;
      revMsgDirty = true;
    }
    if (!dryRun) {
      if (handledCount > 0 && failedCount === 0) {
        thread.addLabel(processedRevLabel);
      } else if (failedCount > 0) {
        thread.addLabel(errorRevLabel);
      }
    }
  }
  if (revMsgDirty) {
    _saveProcessedMsgIds(revMsgPropKey, processedRevMsgs, dryRun);
  }
}

// Node.js 单元测试兼容导出（Google Apps Script V8 运行时下自动跳过）
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    CONFIG,
    VALID_ACTIONS,
    isValidIsoDate,
    normalizeCode,
    sanitizeDocText,
    extractOrderJsonFromText,
    validateOrderPayload,
    parseAccountFromFilename,
    parseAccountFromSubject,
    hasLiteralOrderTag,
    hasLiteralReviewTag,
    buildScopedGmailQuery,
    resolveRuntimeAuthConfig,
    extractEmailAddress,
    getAllowedAccountsForSender,
    resolveTargetAccountId,
    extractLatestBriefDate,
    hasExistingOrderForDate,
    isPreMarketCheckWindow,
    isLaterOrEqualDate,
    upsertCloudReceipt,
    parseReviewFromFilename,
    parseReviewFromSubject,
    extractLessonsFromReview,
    hasUpgradeProposal,
    appendLessonsToLedger,
  };
}
