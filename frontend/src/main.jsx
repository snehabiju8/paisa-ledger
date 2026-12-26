import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./styles.css";

const API = "/api";

function newKey() {
  return crypto.randomUUID();
}

function paiseToRupees(paise) {
  const whole = Math.floor(paise / 100);
  const fraction = Math.abs(paise % 100).toString().padStart(2, "0");
  const formatted = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 }).format(whole);
  return `₹ ${formatted}.${fraction}`;
}

function rupeesToPaise(value) {
  const match = value.trim().match(/^(\d+)(?:\.(\d{1,2}))?$/);
  if (!match) return null;
  const whole = match[1];
  const fraction = (match[2] || "").padEnd(2, "0");
  if (whole.length > 12) return null;
  return BigInt(whole) * 100n + BigInt(fraction || "0");
}

async function apiRequest(path, { method = "GET", userId, adminToken, idem, body } = {}) {
  const headers = {};
  if (userId) headers["X-User-Id"] = String(userId);
  if (adminToken) headers["X-Admin-Token"] = adminToken;
  if (idem) headers["Idempotency-Key"] = idem;
  if (body !== undefined) headers["Content-Type"] = "application/json";

  let response;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 30000);
  try {
    response = await fetch(`${API}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (error) {
    return { networkError: true, message: "Could not reach the service. Check your connection." };
  } finally {
    clearTimeout(timeout);
  }

  let payload = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (!response.ok) {
    return {
      status: response.status,
      code: payload?.code,
      message: payload?.message || `Request failed (${response.status}).`,
    };
  }
  return { status: response.status, data: payload };
}

function Status({ value }) {
  const normalized = String(value || "").toLowerCase();
  const label = normalized === "posted" ? "Posted" : normalized === "held" ? "Held" : normalized === "rejected" ? "Rejected" : String(value || "Unknown");
  return <span className={`status status-${normalized}`}><span aria-hidden="true" />{label}</span>;
}

const RISK_REASONS = {
  LARGE_AMOUNT: "Amount is above the large-payment limit",
  KYC_DAILY_LIMIT: "Over the daily limit for an unverified user",
  VELOCITY: "Too many payments in a short time",
  NEW_PAYEE_HIGH_VALUE: "Large first payment to this recipient",
  RISK_CHECK_FALLBACK: "Risk check was unavailable",
};

function historyType(entry) {
  if (entry.type === "topup") return "Top-up";
  if (entry.type === "withdrawal") return "Withdrawal";
  if (entry.type === "fee") return "Fee";
  if (entry.type === "reversal") return "Reversal";
  return entry.direction === "debit" ? "Sent" : "Received";
}

function historyCounterparty(entry) {
  if (entry.type === "topup") return "To this wallet";
  if (entry.type === "withdrawal") return "From this wallet";
  if (entry.type === "fee") return "Ledger fee";
  if (entry.type === "reversal") return "Reversal";
  return entry.direction === "debit"
    ? `To wallet ${entry.counterparty_wallet_id}`
    : `From wallet ${entry.counterparty_wallet_id}`;
}

function App() {
  const [area, setArea] = useState("user");
  const [userId, setUserId] = useState("");
  const [walletId, setWalletId] = useState("");
  const [signedIn, setSignedIn] = useState(false);
  const [adminToken, setAdminToken] = useState("");
  const [adminSignedIn, setAdminSignedIn] = useState(false);

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="header-container">
          <div className="brand">Paisa Ledger</div>
          <nav className="area-tabs" aria-label="Application area">
            <button className={area === "user" ? "active" : ""} onClick={() => setArea("user")}>User</button>
            <button className={area === "admin" ? "active" : ""} onClick={() => setArea("admin")}>Admin</button>
          </nav>
        </div>
      </header>
      {area === "user" ? (
        <UserArea
          userId={userId}
          setUserId={setUserId}
          walletId={walletId}
          setWalletId={setWalletId}
          signedIn={signedIn}
          setSignedIn={setSignedIn}
        />
      ) : (
        <AdminArea adminToken={adminToken} setAdminToken={setAdminToken} signedIn={adminSignedIn} setSignedIn={setAdminSignedIn} />
      )}
    </div>
  );
}

function Login({ type = "demo", userId, setUserId, walletId, setWalletId, onLogin }) {
  const [userError, setUserError] = useState("");

  function submit(event) {
    event.preventDefault();
    if (!/^[1-9]\d*$/.test(userId) || !/^[1-9]\d*$/.test(walletId)) {
      setUserError("Enter a valid user ID and wallet ID.");
      return;
    }
    setUserError("");
    onLogin();
  }

  return (
    <main className="login-wrap">
      <section className="login-panel" aria-labelledby="demo-login-title">
        <h1 id="demo-login-title">Open a demo account</h1>
        <p className="muted">Demo sign-in. Enter a user ID and wallet ID. This is not secure authentication.</p>
        <form onSubmit={submit}>
          <label>
            User ID
            <input inputMode="numeric" value={userId} onChange={(e) => setUserId(e.target.value)} />
          </label>
          <label>
            Wallet ID
            <input inputMode="numeric" value={walletId} onChange={(e) => setWalletId(e.target.value)} />
          </label>
          {userError && <div className="inline-error" role="alert">{userError}</div>}
          <button className="primary" type="submit">Open demo account</button>
        </form>
      </section>
    </main>
  );
}

function UserArea({ userId, setUserId, walletId, setWalletId, signedIn, setSignedIn }) {
  const [balance, setBalance] = useState(null);
  const [entries, setEntries] = useState([]);
  const [loading, setLoading] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [recipient, setRecipient] = useState("");
  const [amount, setAmount] = useState("");
  const [note, setNote] = useState("");
  const [sending, setSending] = useState(false);
  const paymentKey = useRef(null);

  async function refresh() {
    setLoading(true);
    setHistoryLoading(true);
    setError("");
    const [balanceResult, statementResult] = await Promise.all([
      apiRequest(`/wallets/${walletId}/balance`, { userId }),
      apiRequest(`/wallets/${walletId}/history?limit=20`, { userId }),
    ]);
    setLoading(false);
    setHistoryLoading(false);
    if (balanceResult.status >= 400 || balanceResult.networkError) {
      setError(balanceResult.message);
      setBalance(null);
    } else {
      setBalance(balanceResult.data.balance_paise);
    }
    if (statementResult.status >= 400 || statementResult.networkError) {
      setError(statementResult.message);
      setEntries([]);
    } else {
      setEntries(statementResult.data.entries || []);
    }
  }

  useEffect(() => {
    if (signedIn) refresh();
  }, [signedIn]);

  function changePaymentField(setter, value) {
    if (sending) return;
    setter(value);
    paymentKey.current = newKey();
  }

  async function sendPayment(event) {
    event.preventDefault();
    if (sending) return;
    setError("");
    setSuccess("");

    if (!/^[1-9]\d*$/.test(recipient)) {
      setError("Enter a valid recipient wallet ID.");
      return;
    }
    if (!/^\d+(?:\.\d{1,2})?$/.test(amount)) {
      setError("Enter an amount in rupees with no more than two decimal places.");
      return;
    }
    const paise = rupeesToPaise(amount);
    if (paise === null || paise <= 0n) {
      setError("Enter a valid positive amount.");
      return;
    }
    if (paise > 1000000000000n) {
      setError("Amount is above the allowed limit.");
      return;
    }

    if (!paymentKey.current) paymentKey.current = newKey();
    setSending(true);
    const result = await apiRequest("/transfers", {
      method: "POST",
      userId,
      idem: paymentKey.current,
      body: {
        from_wallet_id: Number(walletId),
        to_wallet_id: Number(recipient),
        amount_paise: Number(paise),
        note: note || null,
      },
    });
    setSending(false);

    if (result.status === 201) {
      setSuccess(`Payment sent. Transfer ${result.data.id}.`);
      paymentKey.current = newKey();
      setRecipient("");
      setAmount("");
      setNote("");
      await refresh();
    } else if (result.networkError || result.status === 408 || result.status === 429 || result.status >= 500 || result.code === "IDEMPOTENCY_KEY_IN_PROGRESS") {
      setError(`${result.message} Your payment key was kept. Retry to replay the same attempt.`);
    } else {
      setError(result.message);
      paymentKey.current = newKey();
    }
  }

  function signOut() {
    setSignedIn(false);
    setBalance(null);
    setEntries([]);
    setSuccess("");
    setError("");
  }

  if (!signedIn) {
    return (
      <Login
        userId={userId}
        setUserId={setUserId}
        walletId={walletId}
        setWalletId={setWalletId}
        onLogin={() => setSignedIn(true)}
      />
    );
  }

  return (
    <main className="main-content">
      <div className="account-bar">
        <div>
          <p className="account-meta">User {userId} · Wallet {walletId}</p>
        </div>
        <button className="text-button" type="button" onClick={signOut}>Sign out</button>
      </div>

      {error && <div className="notice error" role="alert">{error}</div>}
      {success && <div className="notice success" role="status">{success}</div>}

      <section className="balance-block" aria-labelledby="balance-title">
        <p id="balance-title">Available balance</p>
        {loading ? <div className="skeleton balance-skeleton" /> : balance === null ? <strong>Unavailable</strong> : <strong>{paiseToRupees(balance)}</strong>}
      </section>

      <section className="send-section" aria-labelledby="send-title">
        <h2 id="send-title">Send money</h2>
        <form className="send-form" onSubmit={sendPayment}>
          <label>
            Recipient wallet
            <input inputMode="numeric" value={recipient} disabled={sending} onChange={(e) => changePaymentField(setRecipient, e.target.value)} />
          </label>
          <label>
            Amount in ₹
            <input inputMode="decimal" placeholder="0.00" value={amount} disabled={sending} onChange={(e) => changePaymentField(setAmount, e.target.value)} />
          </label>
          <label className="note-field">
            <span>Note <span className="optional">(optional)</span></span>
            <input maxLength={280} value={note} disabled={sending} onChange={(e) => changePaymentField(setNote, e.target.value)} />
          </label>
          <button className="primary send-button" type="submit" disabled={sending}>
            {sending ? "Sending…" : "Send money"}
          </button>
        </form>
      </section>

      <section className="history-section" aria-labelledby="history-title">
        <div className="section-heading">
          <h2 id="history-title">Transaction history</h2>
        </div>
        <p className="history-note">History includes posted, held and rejected transfers for this wallet.</p>
        {historyLoading ? (
          <div className="table-state" role="status">Loading transactions…</div>
        ) : entries.length === 0 ? (
          <div className="table-state">No transactions in this wallet yet.</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Type</th>
                  <th>To / From</th>
                  <th className="money">Amount</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {entries.map((entry) => (
                  <tr key={entry.entry_id}>
                    <td>{new Date(entry.created_at).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" })}</td>
                    <td>{historyType(entry)}</td>
                    <td>{historyCounterparty(entry)}</td>
                    <td className={`money ${entry.direction === "debit" ? "debit" : "credit"}`}>
                      {entry.direction === "debit" ? "− " : "+ "}{paiseToRupees(entry.amount_paise)}
                    </td>
                    <td><Status value={entry.status} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </main>
  );
}

function AdminArea({ adminToken, setAdminToken, signedIn, setSignedIn }) {
  const [items, setItems] = useState([]);
  const [selectedId, setSelectedId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [confirmAction, setConfirmAction] = useState(null);
  const [reason, setReason] = useState("");
  const [pending, setPending] = useState(false);
  const adminKey = useRef(null);

  async function loadQueue() {
    setLoading(true);
    setError("");
    const result = await apiRequest("/admin/transfers?status=held&limit=50", { adminToken });
    setLoading(false);
    if (result.status === 401) {
      setError("The admin token is missing or invalid.");
      setSignedIn(false);
      setItems([]);
      return;
    }
    if (result.status >= 400 || result.networkError) {
      setError(result.message);
      return;
    }
    setItems(result.data.transfers || []);
    if (!selectedId && result.data.transfers?.length) setSelectedId(result.data.transfers[0].id);
  }

  useEffect(() => {
    if (signedIn) loadQueue();
  }, [signedIn]);

  const selected = items.find((item) => item.id === selectedId) || null;

  function openConfirm(action) {
    setReason("");
    adminKey.current = newKey();
    setConfirmAction(action);
  }

  async function decide() {
    if (!confirmAction || !selected || pending) return;
    setPending(true);
    setError("");
    setSuccess("");
    if (!adminKey.current) adminKey.current = newKey();
    const result = await apiRequest(`/admin/transfers/${selected.id}/${confirmAction}`, {
      method: "POST",
      adminToken,
      idem: adminKey.current,
      body: { reason: reason || null },
    });
    setPending(false);
    setConfirmAction(null);

    if (result.status === 200) {
      setSuccess(`Transfer ${selected.id} was ${confirmAction === "release" ? "approved" : "rejected"}.`);
      adminKey.current = newKey();
      await loadQueue();
    } else if (result.networkError || result.status === 408 || result.status === 429 || result.status >= 500 || result.code === "IDEMPOTENCY_KEY_IN_PROGRESS") {
      setError(`${result.message} The same idempotency key was kept.`);
    } else {
      setError(result.message);
      adminKey.current = newKey();
    }
  }

  if (!signedIn) {
    return (
      <main className="login-wrap">
        <section className="login-panel" aria-labelledby="admin-login-title">
          <h1 id="admin-login-title">Admin sign-in</h1>
          <p className="muted">You'll need to enter the token again if you reload the page.</p>
          <form onSubmit={(event) => { event.preventDefault(); if (adminToken) setSignedIn(true); }}>
            <label>
              Admin token
              <input type="password" autoComplete="off" value={adminToken} onChange={(e) => setAdminToken(e.target.value)} />
            </label>
            <button className="primary" type="submit" disabled={!adminToken}>Open review queue</button>
          </form>
        </section>
      </main>
    );
  }

  return (
    <main className="main-content admin-content">
      <div className="account-bar">
        <div>
          <h1 className="page-heading">Held transfers</h1>
        </div>
        <button className="text-button" type="button" onClick={() => { setSignedIn(false); setAdminToken(""); setItems([]); }}>Clear token</button>
      </div>
      {error && <div className="notice error" role="alert">{error}</div>}
      {success && <div className="notice success" role="status">{success}</div>}

      {loading ? (
        <div className="table-state" role="status">Loading held transfers…</div>
      ) : items.length === 0 ? (
        <div className="table-state">No held transfers.</div>
      ) : (
        <div className="admin-layout">
          <aside className="held-list" aria-label="Held transfers">
            {items.map((item) => (
              <button
                type="button"
                key={item.id}
                className={item.id === selectedId ? "held-row selected" : "held-row"}
                onClick={() => setSelectedId(item.id)}
              >
                <span className="held-row-amount">{paiseToRupees(item.amount_paise)}</span>
                <span className="held-row-meta">{new Date(item.created_at).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" })}</span>
                <span className="held-row-wallets">Wallet {item.from_wallet_id} → Wallet {item.to_wallet_id}</span>
              </button>
            ))}
          </aside>
          {selected && (
            <section className="detail-panel" aria-labelledby="detail-title">
              <div className="detail-heading">
                <div>
                  <h2 id="detail-title">Transfer {selected.id}</h2>
                </div>
                <Status value="held" />
              </div>
              <dl className="transfer-details">
                <div><dt>Amount</dt><dd className="money">{paiseToRupees(selected.amount_paise)}</dd></div>
                <div><dt>Sender</dt><dd>Wallet {selected.from_wallet_id}</dd></div>
                <div><dt>Recipient</dt><dd>Wallet {selected.to_wallet_id}</dd></div>
              </dl>
              <div className="reason-block">
                <h3>Why it is held</h3>
                {selected.flags?.length ? (
                  <ul>
                    {selected.flags.map((flag, index) => (
                      <li key={`${flag.rule_code}-${index}`}>
                        <strong>{RISK_REASONS[flag.rule_code] || flag.explanation || flag.rule_code}</strong>
                        {flag.llm_label && <span>Review label: {flag.llm_label}</span>}
                      </li>
                    ))}
                  </ul>
                ) : <p>No rule reasons were returned.</p>}
              </div>
              <div className="detail-actions">
                <button className="secondary danger" type="button" onClick={() => openConfirm("reject")}>Reject</button>
                <button className="primary" type="button" onClick={() => openConfirm("release")}>Approve</button>
              </div>
            </section>
          )}
        </div>
      )}

      {confirmAction && (
        <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget && !pending) setConfirmAction(null); }}>
          <section className="confirm-modal" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
            <p className="eyebrow">Confirm decision</p>
            <h2 id="confirm-title">{confirmAction === "release" ? "Approve this transfer?" : "Reject this transfer?"}</h2>
            <p>{paiseToRupees(selected.amount_paise)} from Wallet {selected.from_wallet_id} to Wallet {selected.to_wallet_id}.</p>
            <label>
              Reason <span className="optional">(optional)</span>
              <textarea maxLength={280} value={reason} disabled={pending} onChange={(e) => setReason(e.target.value)} />
            </label>
            <div className="modal-actions">
              <button className="secondary" type="button" disabled={pending} onClick={() => setConfirmAction(null)}>Cancel</button>
              <button className={confirmAction === "reject" ? "secondary danger" : "primary"} type="button" disabled={pending} onClick={decide}>
                {pending ? "Working…" : confirmAction === "release" ? "Approve" : "Reject"}
              </button>
            </div>
          </section>
        </div>
      )}
    </main>
  );
}

createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
