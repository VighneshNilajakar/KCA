/*
 * Optional browser smoke test. Start the app first (see README), install
 * Playwright, then run:
 *   BASE_URL=http://127.0.0.1:8000 node scripts/browser_smoke.cjs
 *
 * Defaults to the installed Edge channel on Windows. Set BROWSER_CHANNEL to
 * another Playwright channel, or set PLAYWRIGHT_MODULE to an absolute module
 * path when Playwright is installed outside this project.
 */
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");

const BASE = process.env.BASE_URL || "http://127.0.0.1:8000";

async function fetchState(sessionId) {
  const response = await fetch(`${BASE}/api/sessions/${sessionId}/state`);
  if (!response.ok) throw new Error(`state fetch failed: ${response.status}`);
  return response.json();
}

async function waitForApi(sessionId, predicate, timeoutMs = 10000, label = "api") {
  const deadline = Date.now() + timeoutMs;
  let last;
  while (Date.now() < deadline) {
    last = await fetchState(sessionId);
    if (predicate(last)) return last;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`${label} timed out; last=${JSON.stringify(last && last.turns)}`);
}

async function waitTurnStatus(page, text, statuses, timeout = 15000) {
  await page.waitForFunction(
    ({ text, statuses }) => {
      const turns = [...document.querySelectorAll(".turn")];
      const turn = turns.find((candidate) => candidate.textContent.includes(text));
      if (!turn) return false;
      const badge = turn.querySelector(".status");
      return badge && statuses.includes(badge.textContent.trim());
    },
    { text, statuses },
    { timeout }
  );
}

async function waitBadge(page, fragment, timeout = 10000) {
  await page.waitForFunction(
    (fragment) =>
      document
        .querySelector("#connectionBadge")
        .textContent.includes(fragment),
    fragment,
    { timeout }
  );
}

async function openDevPanel(page) {
  await page.evaluate(() => {
    const panel = document.querySelector("#devPanel");
    if (panel) panel.open = true;
  });
}

(async () => {
  const browser = await chromium.launch({
    channel: process.env.BROWSER_CHANNEL || "msedge",
    headless: true,
  });
  const context = await browser.newContext();
  const page = await context.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  page.on("console", (message) => {
    if (message.type() === "error") consoleErrors.push(message.text());
  });

  await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
  await openDevPanel(page);
  await waitBadge(page, "restored");
  const sessionId = (await page.locator("#sessionId").textContent()).trim();
  if (!/^[A-Za-z0-9_-]{8,64}$/.test(sessionId)) {
    throw new Error(`invalid session id in UI: ${sessionId}`);
  }
  console.log("1. page loaded and restored; session", sessionId);

  await page.reload({ waitUntil: "domcontentloaded" });
  await openDevPanel(page);
  await waitBadge(page, "restored");
  const sessionAfterReload = (await page.locator("#sessionId").textContent()).trim();
  if (sessionAfterReload !== sessionId) {
    throw new Error("session ID did not survive page reload");
  }
  console.log("2. session ID survived reload:", sessionId);

  await page.fill("#delayInput", "100");
  await page.fill("#messageInput", "browser typed hello");
  await page.click("#submitBtn");
  await waitTurnStatus(page, "browser typed hello", ["acknowledged"]);
  const firstTurnText = await page
    .locator(".turn", { hasText: "browser typed hello" })
    .textContent();
  if (!firstTurnText.includes("Synthetic reply")) {
    throw new Error("synthetic response was not rendered");
  }
  console.log("3. typed message processed, delivered, and acknowledged");

  await page.click("#disconnectBtn");
  await waitBadge(page, "disconnected");
  await page.fill("#messageInput", "queued while offline");
  await page.click("#submitBtn");
  await waitTurnStatus(page, "queued while offline", ["queued"]);
  await page.click("#reconnectBtn");
  await waitBadge(page, "restored");
  await waitTurnStatus(page, "queued while offline", ["acknowledged"]);
  let state = await fetchState(sessionId);
  const queuedTurns = state.turns.filter(
    (turn) => turn.user_text === "queued while offline"
  );
  if (queuedTurns.length !== 1) {
    throw new Error(`offline queue created ${queuedTurns.length} turns`);
  }
  console.log("4. offline-queued message retried with same ID and accepted once");

  await page.fill("#delayInput", "1200");
  await page.fill("#messageInput", "processing during outage");
  await page.click("#submitBtn");
  await waitTurnStatus(page, "processing during outage", ["accepted", "processing"]);
  await page.click("#disconnectBtn");
  await waitBadge(page, "disconnected");
  await page.waitForTimeout(1500);
  state = await waitForApi(
    sessionId,
    (current) =>
      current.turns.some(
        (turn) =>
          turn.user_text === "processing during outage" &&
          turn.response !== null
      ),
    10000,
    "offline processing"
  );
  const offlineTurn = state.turns.find(
    (turn) => turn.user_text === "processing during outage"
  );
  if (offlineTurn.response.acknowledged) {
    throw new Error("response was acknowledged while client was offline");
  }
  await page.click("#reconnectBtn");
  await waitBadge(page, "restored");
  await waitTurnStatus(page, "processing during outage", ["acknowledged"]);
  console.log("5. response persisted while offline, restored, then acknowledged");

  await page.check("#dropAck");
  await page.fill("#delayInput", "0");
  await page.fill("#messageInput", "drop this ack");
  await page.click("#submitBtn");
  await page.waitForFunction(
    () => document.querySelector("#eventLog").textContent.includes("ack_dropped"),
    null,
    { timeout: 15000 }
  );
  await waitTurnStatus(page, "drop this ack", ["acknowledged"], 20000);
  const responseBlocks = await page
    .locator(".turn", { hasText: "drop this ack" })
    .locator(".response")
    .count();
  if (responseBlocks !== 1) {
    throw new Error(`expected one rendered response, got ${responseBlocks}`);
  }
  state = await fetchState(sessionId);
  const droppedAckTurn = state.turns.find(
    (turn) => turn.user_text === "drop this ack"
  );
  if (!droppedAckTurn.response.acknowledged) {
    throw new Error("dropped-ACK response was not eventually acknowledged");
  }
  if (droppedAckTurn.response.delivery_attempts < 2) {
    throw new Error("server did not retry the dropped-ACK response");
  }
  console.log(
    "6. dropped ACK caused retry; UI kept one response; ACK eventually applied"
  );

  const beforeProvisional = await fetchState(sessionId);
  await page.fill("#transcriptInput", "provisional browser text");
  await page.click("#provisionalBtn");
  await page.waitForFunction(
    () =>
      !document.querySelector("#provisionalArea").classList.contains("hidden") &&
      document
        .querySelector("#provisionalText")
        .textContent.includes("provisional browser text"),
    null,
    { timeout: 5000 }
  );
  const afterProvisional = await fetchState(sessionId);
  if (
    afterProvisional.turns.some((turn) =>
      turn.user_text.includes("provisional browser text")
    )
  ) {
    throw new Error("provisional text became a durable turn");
  }
  if (afterProvisional.turns.length !== beforeProvisional.turns.length) {
    throw new Error("provisional update changed durable turn count");
  }
  console.log("7. provisional transcript stayed out of durable history");

  await page.click("#finalizeBtn");
  await page.waitForFunction(
    () => document.querySelector("#provisionalArea").classList.contains("hidden"),
    null,
    { timeout: 5000 }
  );
  await waitTurnStatus(page, "provisional browser text", ["acknowledged"]);
  await page.click("#repeatFinalizeBtn");
  await page.waitForFunction(
    () => document.querySelector("#eventLog").textContent.includes("duplicate_accepted"),
    null,
    { timeout: 10000 }
  );
  state = await fetchState(sessionId);
  const finalizedTurns = state.turns.filter(
    (turn) => turn.user_text === "provisional browser text"
  );
  if (finalizedTurns.length !== 1) {
    throw new Error(`repeated finalization created ${finalizedTurns.length} turns`);
  }
  if (finalizedTurns[0].origin !== "transcript") {
    throw new Error("finalized transcript did not keep transcript origin");
  }
  console.log("8. final transcript committed once; repeated finalization deduped");

  const restoreTimings = [];
  for (let trial = 0; trial < 10; trial += 1) {
    await page.click("#disconnectBtn");
    await waitBadge(page, "disconnected");
    const priorRestores = await page
      .locator("#eventLog li")
      .filter({ hasText: "session_state_received" })
      .count();
    await page.evaluate(() => {
      window.__reconnectStarted = performance.now();
    });
    await page.click("#reconnectBtn");
    await waitBadge(page, "restored");
    await page.waitForFunction(
      (prior) =>
        [...document.querySelectorAll("#eventLog li")].filter((item) =>
          item.textContent.includes("session_state_received")
        ).length > prior,
      priorRestores,
      { timeout: 10000 }
    );
    const elapsed = await page.evaluate(
      () => performance.now() - window.__reconnectStarted
    );
    restoreTimings.push(elapsed);
  }
  const sortedTimings = [...restoreTimings].sort((a, b) => a - b);
  const browserP95 = sortedTimings[Math.ceil(0.95 * sortedTimings.length) - 1];
  console.log(
    "9. browser reconnect ms=",
    restoreTimings.map((value) => Math.round(value * 100) / 100),
    "p95=",
    Math.round(browserP95 * 100) / 100
  );
  if (browserP95 > 1500) {
    throw new Error(`browser reconnect p95 exceeded target: ${browserP95}ms`);
  }

  await page.reload({ waitUntil: "domcontentloaded" });
  await openDevPanel(page);
  await waitBadge(page, "restored");
  for (const text of [
    "browser typed hello",
    "queued while offline",
    "processing during outage",
    "drop this ack",
    "provisional browser text",
  ]) {
    await page.locator(".turn", { hasText: text }).first().waitFor({ timeout: 10000 });
  }
  const logText = await page.locator("#eventLog").textContent();
  if (!logText.includes("response_persisted") || !logText.includes("ack_applied")) {
    throw new Error("restored event log is missing server lifecycle events");
  }
  console.log("10. reload restored conversation and server event log");

  if (pageErrors.length) throw new Error(`page errors: ${pageErrors.join(" | ")}`);
  if (consoleErrors.length) {
    throw new Error(`console errors: ${consoleErrors.join(" | ")}`);
  }
  console.log("11. no browser page or console errors");

  console.log("BROWSER SMOKE PASSED", { sessionId, turns: state.turns.length });
  await browser.close();
})().catch(async (error) => {
  console.error("BROWSER SMOKE FAILED", error);
  process.exit(1);
});
