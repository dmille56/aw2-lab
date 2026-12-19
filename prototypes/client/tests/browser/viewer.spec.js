import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { readFile } from "node:fs/promises";
const fixture = JSON.parse(
  await readFile(new URL("../fixtures/state.json", import.meta.url), "utf8"),
);
const token = "synthetic-player-token-0123456789abcdef";
const diagnostics = new WeakMap();
async function connect(page, tileCount = 4) {
  await page.locator("#match-id").fill(fixture.summary.match_id);
  await page.locator("#token").fill(token);
  await page.locator("#connect button").click();
  await expect(page.locator("#connection")).toHaveText(
    "Live · observing committed match updates",
  );
  await expect(page.locator("#board .tile")).toHaveCount(tileCount);
  await expect(page.locator("#action-unit")).toBeEnabled();
}
async function upload(page, value) {
  await page.locator("#snapshot").setInputFiles({
    name: "state.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(value)),
  });
}
async function rejectCapabilities(page, value, reason) {
  await page.route("**/v1/capabilities", (route) =>
    route.fulfill({ json: value }),
  );
  await page.locator("#match-id").fill(fixture.summary.match_id);
  await page.locator("#token").fill(token);
  await page.locator("#connect button").click();
  await expect(page.locator("#error")).toContainText(reason);
  await page.unroute("**/v1/capabilities");
}
test.beforeEach(async ({ page, request }) => {
  await request.post("/__test/reset");
  const messages = {
    errors: [],
    expectedRevocation: false,
    expectedDroppedReceipt: false,
  };
  diagnostics.set(page, messages);
  page.on("pageerror", (error) => {
    messages.errors.push(error.message);
  });
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    // A denied event reconnect is expected only in the explicit revocation scenario.
    if (
      messages.expectedRevocation &&
      message.location().url.endsWith("/events") &&
      message.text().includes("403")
    )
      return;
    if (
      messages.expectedDroppedReceipt &&
      message.location().url.endsWith("/commands") &&
      message.text().includes("net::ERR_FAILED")
    )
      return;
    if (
      messages.expectedActionRejection &&
      message.location().url.endsWith("/commands") &&
      message.text().includes("409")
    )
      return;
    if (
      messages.expectedStatusFailure &&
      message.location().url.includes("/commands/") &&
      message.text().includes("503")
    )
      return;
    messages.errors.push(message.text());
  });
  await page.route("**/favicon.ico", (route) => route.fulfill({ status: 204 }));
  await page.goto("/client/");
});
test.afterEach(async ({ page }) => {
  if (!(await page.locator("#disconnect").isDisabled()))
    await page.locator("#disconnect").click();
  expect(diagnostics.get(page).errors).toEqual([]);
});
test("places the saved-match timeline directly below the map", async ({
  page,
}) => {
  const revision = fixture.summary.revision;
  const next = structuredClone(fixture);
  next.summary.revision = revision + 1;
  next.observation.revision = revision + 1;
  const steps = [fixture, next].map((state, index) => ({
    label: index === 0 ? "Opening position" : "Next position",
    revision: state.summary.revision,
    has_board: true,
    turn_boundary: index === 0,
    status: "committed",
    action: null,
    player_slot: null,
    error: null,
  }));
  await page.route("**/replay/timeline", (route) =>
    route.fulfill({
      json: {
        contract_version: 1,
        match_id: fixture.summary.match_id,
        steps,
        warnings: [],
        ai_usage: {
          estimated_cost: "$0.003000 (partial)",
          players: [
            {
              slot: "slot_1",
              models: ["provider/first", "provider/second"],
              configured_model: false,
              estimated_cost: "$0.003000",
              thinking: "high",
            },
            {
              slot: "slot_2",
              models: ["provider/configured"],
              configured_model: true,
              estimated_cost: null,
            },
          ],
        },
      },
    }),
  );
  await page.route("**/replay/positions/*", (route) =>
    route.fulfill({
      json: route.request().url().endsWith(`/${revision}`) ? fixture : next,
    }),
  );
  await page.goto(`/client/?mode=replay#replay=${token}`);

  // Replay viewers keep only the UI settings card; the connection and
  // snapshot disclosure would be empty.
  await expect(page.locator(".client-settings")).toHaveCount(0);
  await expect(page.locator("details.ui-settings")).toBeVisible();
  const timeline = page.getByRole("region", { name: "Match timeline" });
  const status = timeline.getByRole("status");
  const usage = page.getByRole("region", {
    name: "AI models and inference costs",
  });
  await expect(usage.getByText("Match total (estimated USD)")).toBeVisible();
  await expect(
    usage.getByText("$0.003000 (partial)", { exact: true }),
  ).toBeVisible();
  const firstPlayer = usage.getByRole("listitem").first();
  await expect(firstPlayer.getByText("high", { exact: true })).toBeVisible();
  await expect(
    firstPlayer.getByText("provider/first", { exact: true }),
  ).toBeVisible();
  await expect(
    firstPlayer.getByText("provider/second", { exact: true }),
  ).toBeVisible();
  await expect(
    firstPlayer.getByText("$0.003000", { exact: true }),
  ).toBeVisible();
  const secondPlayer = usage.getByRole("listitem").last();
  await expect(
    secondPlayer.getByText("Unavailable", { exact: true }),
  ).toBeVisible();
  await expect(
    secondPlayer.getByText("provider/configured", { exact: true }),
  ).toBeVisible();
  await expect(
    secondPlayer.getByText("Configured model", { exact: true }),
  ).toBeVisible();
  await expect(secondPlayer).not.toContainText("$");
  await expect(page.locator("#board .tile")).toHaveCount(4);
  await expect(status).toContainText(`Revision ${revision}`);
  await expect(status).not.toContainText("Loading board");
  for (const width of [1280, 360]) {
    await page.setViewportSize({ width, height: 960 });
    await expect(page.locator(".map-panel + .replay-panel")).toBeVisible();
    const map = await page
      .getByRole("region", { name: "Map", exact: true })
      .boundingBox();
    const controls = await timeline.boundingBox();
    expect(controls.y).toBeGreaterThanOrEqual(map.y + map.height);
    expect(controls.x).toBeCloseTo(map.x);
    expect(controls.x + controls.width).toBeLessThanOrEqual(width);
    const usagePanel = await usage.boundingBox();
    expect(usagePanel.x + usagePanel.width).toBeLessThanOrEqual(width);
  }

  await page.getByRole("link", { name: "Skip to match timeline" }).focus();
  await page.keyboard.press("Enter");
  await expect(timeline.getByRole("heading")).toBeFocused();
  await timeline.getByRole("button", { name: "Next action" }).click();
  await expect(status).toContainText(`Revision ${revision + 1}`);
  await expect(status).not.toContainText("Loading board");
  await page.keyboard.press("ArrowLeft");
  await expect(status).toContainText(`Revision ${revision}`);
});
test("keeps turn context visible while connection and match details can be expanded", async ({
  page,
}) => {
  await connect(page);
  await expect(page.getByLabel("Current turn")).toContainText("Your turn");
  await expect(page.locator("#board-turn")).toContainText("Your turn");
  await expect(page.locator("#board-turn")).toContainText("Player 1");
  await expect(page.getByLabel("Player status")).toContainText("Andy");
  await expect(page.getByLabel("Player status")).toContainText("funds");
  // UI settings live in their own card, so they stay visible while the
  // connection disclosure is collapsed.
  await expect(page.locator("#theme")).toBeVisible();
  await expect(page.locator("#match-id")).toBeHidden();
  await expect(page.locator("#players")).toBeHidden();
  await expect(page.locator("#refresh")).toBeVisible();
  await expect(page.locator("#disconnect")).toBeVisible();
  await page
    .getByText("Match details and player statistics", { exact: true })
    .click();
  await expect(page.locator("#players")).toBeVisible();
  await page
    .getByText("Connection, display, and snapshots", { exact: true })
    .click();
  await page.getByText("Connect to a match", { exact: true }).click();
  await expect(page.locator("#match-id")).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.getByRole("link", { name: "Skip to gameplay actions" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#draft-heading")).toBeFocused();
  await page.locator("#disconnect").click();
  await expect(page.locator("#match-id")).toBeVisible();
});
test("inspects the board, navigates with keyboard, filters units, and passes accessibility", async ({
  page,
}) => {
  await connect(page);
  await expect(page.locator("#token")).toHaveValue("");
  await expect(page.locator("#board .owner-tag")).toHaveCount(0);
  await expect(page.locator("#board .tile").first()).toHaveAccessibleName(
    /Player 1/,
  );
  await page.locator("#board .tile").first().click();
  await expect(page.locator("#inspector")).toContainText("Infantry");
  await expect(page.locator("#players")).toContainText("Power meter: 0");
  await expect(page.locator("#players")).toContainText("Power uses: 0");
  await expect(page.locator("#players")).toContainText(
    "Charge thresholds: Power 32,400 charge units · Super 64,800 charge units (next use; reference only)",
  );
  await expect(page.locator("#players")).toContainText("CO power: Inactive");
  await page.keyboard.press("ArrowRight");
  await expect(page.locator("#inspector")).toContainText("Tile (1, 0)");
  await page.locator("#filter").fill("Player 2");
  await expect(page.locator("#roster button")).toHaveCount(1);
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa"])
    .analyze();
  expect(results.violations).toEqual([]);
  await expect(page.locator(".workspace")).toHaveScreenshot(
    "board-inspector.png",
  );
});
test("imports and exports a coherent snapshot, rejects incompatible data and shows unknown observations", async ({
  page,
}) => {
  await upload(page, fixture);
  await expect(page.locator("#connection")).toHaveText("Snapshot · read only");
  await expect(page.locator("#board .tile")).toHaveCount(4);
  const pending = page.waitForEvent("download");
  await page.locator("#export").click();
  const download = await pending;
  const stream = await download.createReadStream();
  const chunks = [];
  for await (const chunk of stream) chunks.push(chunk);
  const text = Buffer.concat(chunks).toString();
  expect(JSON.parse(text)).toEqual(fixture);
  expect(text).not.toContain(token);
  const unknown = structuredClone(fixture);
  unknown.observation.game_state.battle.value.players[0].power_meter = {
    status: "unknown",
    value: null,
    reasons: ["Not observed"],
  };
  unknown.observation.game_state.battle.value.players[0].power_use_counter = {
    status: "unknown",
    value: null,
    reasons: ["Counter not observed"],
  };
  unknown.observation.game_state.battle.value.players[0].active_power = 2;
  await upload(page, unknown);
  await expect(page.locator("#players")).toContainText(
    "Power meter: unknown: Not observed",
  );
  await expect(page.locator("#players")).toContainText(
    "Power uses: unknown: Counter not observed",
  );
  await expect(page.locator("#players")).toContainText(
    "CO power: Super Power active",
  );
  await expect(page.locator("#players")).toContainText(
    "Charge thresholds: Unavailable (use count unknown: Counter not observed)",
  );
  const invalid = structuredClone(fixture);
  invalid.observation.game_state.schema_version = 999;
  await upload(page, invalid);
  await expect(page.locator("#error")).toContainText(
    "Unsupported observation schema",
  );
  await expect(page.locator("#board .tile")).toHaveCount(0);
});
test("shows match facts together and explains unavailable observations", async ({
  page,
}) => {
  await upload(page, fixture);
  // Scope to the match-details facts list; the player HUD also renders
  // definition lists inside the match card.
  const values = page.locator("#match .match-details dl dd");
  await expect(values).toHaveText([
    "playable",
    "1",
    "Player 1",
    "clear",
    "false",
    "ready · Map input is recognized; individual action legality is not predicted",
  ]);
  await expect(page.locator("#players")).toContainText("Funds: 0");

  const withoutObservation = structuredClone(fixture);
  withoutObservation.observation = null;
  await upload(page, withoutObservation);
  await expect(values).toHaveText([
    "playable",
    "Unavailable (battle state not observed)",
    "Unavailable (battle state not observed)",
    "unavailable",
    "unavailable",
    "Unavailable (no committed observation)",
  ]);
  await expect(page.locator("#players")).toBeEmpty();
});
test("follows SSE revisions, clears stale screenshots, and loses access on revocation", async ({
  page,
  request,
}) => {
  await connect(page);
  await page.locator("#screenshot-button").click();
  await expect(page.locator("#screenshot")).toBeVisible();
  await request.post("/__test/advance");
  await expect(page.locator("#boundary")).toContainText("Revision 2 ·");
  await expect(page.locator("#screenshot")).toBeHidden();
  await page.locator("#screenshot-button").click();
  await expect(page.locator("#screenshot-label")).toHaveText(
    "Revision 2 · Frame 124",
  );
  diagnostics.get(page).expectedRevocation = true;
  await request.post("/__test/revoke");
  await expect(page.locator("#connection")).toContainText("Authorization lost");
  await expect(page.locator("#board .tile")).toHaveCount(0);
  await expect(page.locator("#screenshot")).toBeHidden();
});
test("reconnects and resynchronizes after a lost event stream", async ({
  page,
  request,
}) => {
  await connect(page);
  await request.post("/__test/advance?disconnect=true");
  await expect(page.locator("#boundary")).toContainText("Revision 2 ·");
  await expect(page.locator("#connection")).toHaveText(
    "Live · observing committed match updates",
  );
  expect(
    (await (await request.get("/__test/stats")).json()).connections,
  ).toBeGreaterThan(1);
});
test("checks advertised contract and schema versions before connecting", async ({
  page,
  request,
}) => {
  const capabilities = await (await request.get("/v1/capabilities")).json();

  const unsupportedContract = structuredClone(capabilities);
  unsupportedContract.contract_version = 2;
  await rejectCapabilities(
    page,
    unsupportedContract,
    "Unsupported API contract version from capabilities: 2",
  );

  const unsupportedGameContract = structuredClone(capabilities);
  unsupportedGameContract.supported_game_contract_versions = [2];
  await rejectCapabilities(
    page,
    unsupportedGameContract,
    "Unsupported game contract version",
  );

  const unsupportedObservation = structuredClone(capabilities);
  unsupportedObservation.supported_match_observation_schema_versions = [2];
  await rejectCapabilities(
    page,
    unsupportedObservation,
    "Unsupported match observation schema version",
  );

  const unsupportedGameState = structuredClone(capabilities);
  unsupportedGameState.supported_game_state_schema_versions = [6];
  await rejectCapabilities(
    page,
    unsupportedGameState,
    "Unsupported game-state schema version",
  );

  const unavailableSse = structuredClone(capabilities);
  unavailableSse.http_sse.available = false;
  unavailableSse.http_sse.unavailable_reason = "Temporarily disabled";
  await rejectCapabilities(
    page,
    unavailableSse,
    "The server reports HTTP SSE unavailable: Temporarily disabled",
  );
});
test("validates the state schema returned by the live server", async ({
  page,
  request,
}) => {
  await request.post("/__test/corrupt-state");
  await page.locator("#match-id").fill(fixture.summary.match_id);
  await page.locator("#token").fill(token);
  await page.locator("#connect button").click();
  await expect(page.locator("#error")).toContainText(
    "Unsupported API contract version",
  );
});
test("rejects screenshot metadata from a different boundary", async ({
  page,
  request,
}) => {
  await connect(page);
  await request.post("/__test/screenshot-mismatch");
  await page.locator("#screenshot-button").click();
  await expect(page.locator("#error")).toContainText("does not match");
  await expect(page.locator("#screenshot")).toBeHidden();
});

test("submits gameplay actions with a revision and follows the command receipt", async ({
  page,
  request,
}) => {
  await connect(page);
  await page.getByRole("button", { name: "End turn", exact: true }).click();
  await expect(page.locator(".command-preview")).toContainText(
    "ready unit unused",
  );
  await expect(page.locator('[aria-label="Unused units"]')).toContainText(
    "Infantry · (0,0)",
  );
  await expect(page.locator(".command-preview")).toContainText("End your turn");
  await page.locator("#submit-action").click();
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
  await expect(page.locator(".command-result")).toContainText(
    "expected revision 1",
  );
  await expect(page.locator(".command-result")).toContainText(
    "Resulting revision 2",
  );
  await expect(page.locator("#boundary")).toContainText("Revision 2 ·");
  await expect(page.locator("#players")).toContainText(
    "Player 2 · two · Active",
  );
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(1);
});

test("confirms surrender explicitly and shows the finished command activity", async ({
  page,
}) => {
  await connect(page);
  await page.getByRole("button", { name: "Surrender", exact: true }).click();
  await expect(page.locator(".command-preview")).toContainText(
    "immediately forfeit this match",
  );
  await expect(page.locator(".command-preview [role=alert]")).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Surrender match", exact: true }),
  ).toBeEnabled();
  await page.locator("#submit-action").click();
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
  await expect(page.locator('[aria-label="Command activity"]')).toContainText(
    "Completed and committed to the match.",
  );
});

test("shows only the player's own match totals in fog", async ({ page }) => {
  const state = structuredClone(fixture);
  state.summary.configuration.rules.fog = true;
  const battle = state.observation.game_state.battle.value;
  battle.fog_enabled = { status: "available", value: true, reasons: [] };
  battle.players[0].funds = 1500;
  battle.players[1].funds = 98765;
  await page.route("**/v1/matches/*/state", (route) =>
    route.fulfill({ json: state }),
  );
  await connect(page);
  const hud = page.getByLabel("Player status");
  const own = hud.locator(".hud-player.player-1");
  const enemy = hud.locator(".hud-player.player-2");
  await expect(own.locator("dd")).toHaveText(["1", "1,000 G", "1", "1,000 G"]);
  await expect(enemy.locator("dd")).toHaveText([
    "Unavailable",
    "Unavailable",
    "Unavailable",
    "Unavailable",
  ]);
  await expect(enemy.locator(".hud-funds")).toContainText("Unavailable");
  await page.getByText("Match details and player statistics").click();
  await expect(page.locator("#players")).not.toContainText("98765");
});

for (const [outcome, title, animation] of [
  ["win", "Victory", "versus-victory"],
  ["loss", "Defeat", "versus-defeat"],
  ["draw", "Draw", "versus-draw"],
  ["unknown", "Match finished", "versus-finished"],
  [null, "Match finished", "versus-finished"],
]) {
  test(`shows the Versus result for ${outcome ?? "a missing outcome"}`, async ({
    page,
  }) => {
    await page.emulateMedia({ reducedMotion: "no-preference" });
    const state = structuredClone(fixture);
    await page.route("**/v1/matches/*/state", (route) =>
      route.fulfill({ json: state }),
    );
    await connect(page);
    const heading = page.locator("#board-turn");
    const empty = page.locator("#empty");
    const summary = page.getByRole("region", { name: "Match summary" });
    await expect(heading).not.toHaveAttribute("data-match-result");
    await expect(summary).toHaveCount(0);

    state.summary.lifecycle = "finished";
    state.summary.revision += 1;
    state.observation.revision += 1;
    state.observation.game_state.battle = {
      status: "unavailable",
      value: null,
      reasons: ["Match finished"],
    };
    state.observation.unit_identities = [];
    state.observation.identity_status = "unavailable";
    state.observation.identity_reasons = ["Match finished"];
    state.observation.action_readiness = "unknown";
    state.observation.action_readiness_reasons = ["Match finished"];
    state.observation.game_state.versus_result = [
      { slot: "slot_2", outcome: outcome === "win" ? "loss" : "win" },
      ...(outcome ? [{ slot: "slot_1", outcome }] : []),
    ];
    if (outcome !== null) state.observation.game_state.versus_final_day = 5;
    if (outcome === "win")
      state.observation.game_state.versus_stats = [
        {
          slot: "slot_1",
          unit_count: 2,
          unit_value: 8_000,
          property_count: 4,
          income: 4_000,
          funds: 2_500,
        },
        {
          slot: "slot_2",
          unit_count: 0,
          unit_value: 0,
          property_count: null,
          income: null,
          funds: 0,
        },
      ];
    await page.locator("#refresh").click();

    await expect(heading).toBeVisible();
    await expect(heading).toContainText(title);
    await expect(
      summary.getByText("Bean Island", { exact: true }),
    ).toBeVisible();
    await expect(summary.locator("dd").nth(1)).toHaveText(
      outcome === null ? "Unavailable" : "5",
    );
    const ownRow = summary.getByRole("row", { name: /^Player 1/ });
    await expect(ownRow).toContainText("one · You");
    await expect(ownRow.getByRole("cell")).toHaveText([
      "Andy",
      "A",
      outcome === null || outcome === "unknown" ? "Unavailable" : title,
    ]);
    await expect(
      summary.getByRole("row", { name: /^Player 2/ }).getByRole("cell"),
    ).toHaveText(["Max", "B", outcome === "win" ? "Defeat" : "Victory"]);
    if (outcome === "win") {
      const stats = summary.locator(".final-player-stats");
      await expect(stats.nth(0).locator("dd")).toHaveText([
        "2",
        "8,000 G",
        "4",
        "4,000 G",
        "2,500 G",
      ]);
      await expect(stats.nth(1).locator("dd")).toHaveText([
        "0",
        "0 G",
        "Unavailable",
        "Unavailable",
        "0 G",
      ]);
      await page.locator("#disconnect").click();
      await expect(summary).toHaveCount(0);
      await page.locator("#match-id").fill(fixture.summary.match_id);
      await page.locator("#token").fill(token);
      await page.locator("#connect button").click();
      await expect(summary.locator("dd").nth(1)).toHaveText("5");
      await expect(ownRow.getByRole("cell").last()).toHaveText("Victory");
      await expect(stats.nth(0).locator("dd").last()).toHaveText("2,500 G");
    } else {
      await expect(
        summary.getByText("Match statistics unavailable."),
      ).toBeVisible();
    }
    await expect(heading).toHaveAttribute(
      "data-match-result",
      outcome ?? "unknown",
    );
    await expect(empty).toContainText("The match has ended");
    await expect(empty).toContainText("result and match summary below");
    await expect(empty).not.toContainText("Lifecycle phase");
    await expect(heading).not.toHaveAttribute("data-your-turn");
    if (outcome === "unknown" || outcome === null)
      await expect(heading).toContainText("Result unavailable");
    const motion = () =>
      heading.evaluate((el) => getComputedStyle(el, "::after").animationName);
    expect(await motion()).toBe(animation);
    await page.emulateMedia({ reducedMotion: "reduce" });
    expect(await motion()).toBe("none");
    await expect(heading).toContainText(title);
  });
}

test("retains recent command activity and distinguishes terminal results", async ({
  page,
  request,
}) => {
  await connect(page);
  const tile = (x, y) => page.locator(`#board [data-x="${x}"][data-y="${y}"]`);
  await tile(0, 0).click();
  await page
    .getByRole("button", { name: "Plan movement", exact: true })
    .click();
  await tile(1, 0).click();
  await page
    .getByRole("button", { name: "Choose action", exact: true })
    .click();
  await page
    .getByRole("dialog", { name: "Unit actions" })
    .getByRole("button", { name: "Move & Wait", exact: true })
    .click();
  await expect(page.locator(".command-result")).toContainText(
    "Completed and committed to the match.",
  );

  await page.getByRole("button", { name: "End turn", exact: true }).click();
  await page.locator("#submit-action").click();
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
  const history = page.locator(".command-history");
  await expect(history).toContainText("Previous actions (1)");
  await history.locator("summary").click();
  await expect(history).toContainText("Move & Wait");
  await expect(history).toContainText("Resulting revision 2");
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(2);
});

test("keeps server error details expandable in command activity", async ({
  page,
}) => {
  await connect(page);
  await page.route("**/commands/*", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const result = await response.json();
    await route.fulfill({
      response,
      json: {
        ...result,
        status: "rejected",
        error: {
          contract_version: 1,
          code: "action_rejected",
          message: "Synthetic server rejection",
          retryable: false,
          details: { reason: "Observed target is out of range", range: 4 },
        },
      },
    });
  });
  await page.getByRole("button", { name: "End turn", exact: true }).click();
  await page.locator("#submit-action").click();
  const details = page.locator(".command-result .command-error-details");
  await expect(details.locator("summary")).toContainText(
    "action_rejected: Synthetic server rejection",
  );
  await expect(details.locator("pre")).toBeHidden();
  await details.locator("summary").click();
  await expect(details.locator("pre")).toContainText(
    "Observed target is out of range",
  );
  await expect(details.locator("pre")).toContainText('"range": 4');
});

test("resets action drafts when the committed revision changes", async ({
  page,
  request,
}) => {
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page
    .getByRole("button", { name: "Plan movement", exact: true })
    .click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await page
    .getByRole("button", { name: "Choose action", exact: true })
    .click();
  await expect(
    page.getByRole("dialog", { name: "Unit actions" }),
  ).toBeVisible();
  await request.post("/__test/advance");
  await expect(page.locator("#boundary")).toContainText("Revision 2");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator(".command-panel")).toContainText(
    "Match state changed",
  );
  await expect(page.locator("#board [data-route-step]")).toHaveCount(0);
});

test("recovers the same match and clears the current action plan", async ({
  page,
  request,
}) => {
  await connect(page);
  const origin = page.locator('#board [data-x="0"][data-y="0"]');
  await origin.click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await expect(
    page.getByRole("dialog", { name: "Unit actions" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Recover session" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator("#board [data-route-step]")).toHaveCount(0);
  await expect(page.locator("#boundary")).toContainText("Revision 1 ·");
  await expect(
    page.getByRole("button", { name: "End turn", exact: true }),
  ).toBeEnabled();
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("unlocks gameplay after a transient status failure on a committed move", async ({
  page,
  request,
}) => {
  await connect(page);
  diagnostics.get(page).expectedStatusFailure = true;
  let polls = 0;
  await page.route("**/v1/matches/*/commands/*", (route) => {
    if (++polls === 1) return route.fulfill({ status: 503 });
    return route.continue();
  });
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await page.getByRole("button", { name: "Move & Wait", exact: true }).click();
  await expect(page.locator("#boundary")).toContainText("Revision 2 ·");
  await expect(page.locator(".command-result")).toContainText("completed");
  await expect(
    page.getByRole("button", { name: "End turn", exact: true }),
  ).toBeEnabled();
  expect(polls).toBeGreaterThan(1);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(1);
});

test("recovers from the board when action readiness changes at the same revision", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  state.observation.action_readiness = "blocked";
  state.observation.action_readiness_reasons = [
    "Waiting for a settled observation",
  ];
  await page.locator("#refresh").click();
  const recovery = page.getByRole("region", { name: "Gameplay recovery" });
  await expect(recovery).toContainText("Waiting for a settled observation");
  const end = page.getByRole("button", { name: "End turn", exact: true });
  await expect(end).toBeDisabled();
  await expect(page.locator("#action-unit")).toBeDisabled();
  state.observation.action_readiness = "ready";
  await recovery.getByRole("button", { name: "Recover session" }).click();
  await expect(recovery).toHaveCount(0);
  await expect(end).toBeEnabled();
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await expect(page.locator("#board [data-acting-unit]")).toHaveCount(1);
  await expect(page.locator("#boundary")).toContainText("Revision 1 ·");
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("safely retries an accepted command after losing its receipt", async ({
  page,
  request,
}) => {
  await connect(page);
  diagnostics.get(page).expectedDroppedReceipt = true;
  let dropFirstReceipt = true;
  await page.route("**/v1/matches/*/commands", async (route) => {
    if (!dropFirstReceipt) return route.continue();
    dropFirstReceipt = false;
    await route.fetch();
    await route.abort("failed");
  });
  await page.getByRole("button", { name: "End turn", exact: true }).click();
  await page.locator("#submit-action").click();
  await expect(page.locator(".command-result")).toContainText(
    "Command status: uncertain",
  );
  await page
    .getByRole("button", { name: "Retry safely with the same request ID" })
    .click();
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
  await expect(page.locator("#boundary")).toContainText("Revision 2 ·");
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(1);
  await page.unroute("**/v1/matches/*/commands");
});

for (const kind of ["move_wait", "move_attack", "move_capture"]) {
  test(`plans ${kind} through board activation and sends its explicit path`, async ({
    page,
  }) => {
    if (kind === "move_capture") {
      const state = structuredClone(fixture);
      state.observation.game_state.battle.value.properties.push({
        x: 1,
        y: 0,
        owner_slot: 0,
        terrain_class: 6,
      });
      await page.route("**/state", (route) => route.fulfill({ json: state }));
    }
    await connect(page);
    const tile = (x, y) =>
      page.locator(`#board [data-x="${x}"][data-y="${y}"]`);
    await tile(0, 0).click();
    await page
      .getByRole("button", { name: "Plan movement", exact: true })
      .click();
    await page.keyboard.press("ArrowRight");
    await expect(page.locator("#board [data-route-step]")).toHaveCount(1);
    await expect(tile(1, 0)).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(tile(1, 0)).toHaveAttribute("data-route-step", "1");
    await page
      .getByRole("button", { name: "Choose action", exact: true })
      .click();
    const sent = page.waitForRequest(
      (request) =>
        request.url().endsWith("/commands") && request.method() === "POST",
    );
    const menu = page.getByRole("dialog", { name: "Unit actions" });
    if (kind === "move_attack") {
      await menu.getByRole("button", { name: "Attack", exact: true }).click();
      await tile(1, 1).click();
      await page
        .getByRole("dialog", { name: "Attack enemy", exact: true })
        .getByRole("button", { name: "Attack", exact: true })
        .click();
    } else
      await menu
        .getByRole("button", {
          name: kind === "move_capture" ? "Capture" : "Move & Wait",
          exact: true,
        })
        .click();
    const body = (await sent).postDataJSON();
    expect(body.expected_revision).toBe(1);
    expect(body.action).toMatchObject({
      kind,
      unit_id: "1",
      path: [{ contract_version: 1, x: 1, y: 0 }],
    });
    if (kind === "move_attack")
      expect(body.action.target).toEqual({ contract_version: 1, x: 1, y: 1 });
    await expect(page.locator(".command-result")).toContainText(
      "Command status: completed",
    );
  });
}

test("opens only empty owned factories and confirms affordable purchases", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.players[0].funds = 1200;
  battle.properties.push({ x: 0, y: 1, terrain_class: 14, owner_slot: 1 });
  battle.properties[0].terrain_class = 14;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await expect(page.getByRole("dialog", { name: "Purchase unit" })).toHaveCount(
    0,
  );
  await page.keyboard.press("Escape");
  await page.locator('#board [data-x="0"][data-y="1"]').click();
  const menu = page.getByRole("dialog", { name: "Purchase unit" });
  await expect(menu).toContainText("Funds: 1,200");
  await expect(menu.getByRole("button", { name: /^Mech / })).toBeDisabled();
  await menu.getByRole("button", { name: /^Infantry / }).click();
  await expect(
    page.getByRole("dialog", { name: "Confirm action" }),
  ).toContainText("Buy Infantry for 1,000 funds");
  await page.keyboard.press("Escape");
  await expect(menu.getByRole("button", { name: /^Infantry / })).toBeFocused();
  await page.keyboard.press("Enter");
  const sent = page.waitForRequest(
    (request) =>
      request.url().endsWith("/commands") && request.method() === "POST",
  );
  await page.locator("#submit-action").click();
  expect((await sent).postDataJSON()).toMatchObject({
    expected_revision: 1,
    action: {
      contract_version: 1,
      kind: "purchase",
      property: { contract_version: 1, x: 0, y: 1 },
      unit_type: "Infantry",
    },
  });
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
});

test("dismisses purchase drafts when selecting another tile or unit", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.players[0].funds = 5000;
  battle.properties.push({ x: 0, y: 1, terrain_class: 14, owner_slot: 1 });
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  const base = page.locator('#board [data-x="0"][data-y="1"]');
  await base.click();
  await page
    .getByRole("dialog", { name: "Purchase unit" })
    .getByRole("button", { name: /^Infantry / })
    .click();
  await expect(page.locator("#submit-action")).toBeEnabled();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await base.click();
  await base.focus();
  await page.keyboard.press("ArrowRight");
  await expect(page.locator("#inspector")).toContainText("Tile (1, 1)");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await base.click();
  await page.locator("#roster button").first().click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

for (const relationship of ["own", "allied", "enemy"]) {
  test(`movement ${relationship === "enemy" ? "blocks enemy units" : `passes through ${relationship} units without ending on them`}`, async ({
    page,
    request,
  }) => {
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    battle.map.width = 3;
    battle.map.tiles = Array.from({ length: 6 }, (_, index) => ({
      x: index % 3,
      y: Math.floor(index / 3),
      terrain_class: 1,
      graphical_tile_id: 1,
      owner_slot: 0,
    }));
    battle.units[1].x = 1;
    battle.units[1].y = 0;
    battle.units[1].used_this_turn = true;
    if (relationship === "own") {
      battle.units[1].army_slot = 1;
      battle.units[1].unit_slot = 1;
      battle.units[1].reference = 2;
      for (const identity of state.observation.unit_identities)
        if (identity.reference === 65) identity.reference = 2;
    }
    if (relationship === "allied")
      battle.players[1].team_id = battle.players[0].team_id;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await page.locator("#match-id").fill(fixture.summary.match_id);
    await page.locator("#token").fill(token);
    await page.locator("#connect button").click();
    await expect(page.locator("#board .tile")).toHaveCount(6);
    await page.locator('#board [data-x="0"][data-y="0"]').click();
    await page
      .getByRole("button", { name: "Plan movement", exact: true })
      .click();
    await page.locator('#board [data-x="1"][data-y="0"]').click();
    if (relationship === "enemy") {
      // The enemy is not added as a movement step; clicking it offers Attack.
      await expect(
        page.getByRole("dialog", { name: "Attack enemy", exact: true }),
      ).toBeVisible();
      await expect(page.locator("#board [data-route-step]")).toHaveCount(1);
    } else {
      await expect(page.locator("#board [data-route-step]")).toHaveCount(2);
      await expect(page.locator(".route-editor")).toContainText(
        "choose an empty tile to finish",
      );
      await page.locator('#board [data-x="2"][data-y="0"]').click();
      await expect(page.locator(".route-editor")).toContainText(
        "(1,0) → (2,0)",
      );
      await page
        .getByRole("button", { name: "Choose action", exact: true })
        .click();
      await expect(
        page
          .getByRole("dialog", { name: "Unit actions" })
          .getByRole("button", { name: "Move & Wait", exact: true }),
      ).toBeEnabled();
    }
    expect((await (await request.get("/__test/stats")).json()).commands).toBe(
      0,
    );
  });
}

test("rejects impossible route steps and cancels movement without deselecting the unit", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.map.width = 5;
  battle.map.tiles = Array.from({ length: 10 }, (_, index) => ({
    x: index % 5,
    y: Math.floor(index / 5),
    terrain_class: index === 5 ? 7 : 1,
    graphical_tile_id: 1,
    owner_slot: 0,
  }));
  battle.units = [battle.units[0]];
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await page.locator("#match-id").fill(fixture.summary.match_id);
  await page.locator("#token").fill(token);
  await page.locator("#connect button").click();
  await expect(page.locator("#board .tile")).toHaveCount(10);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page
    .getByRole("button", { name: "Plan movement", exact: true })
    .click();
  await page.locator('#board [data-x="0"][data-y="1"]').click();
  await expect(page.locator(".command-panel")).toContainText(
    "cannot enter Sea",
  );
  await expect(page.locator("#board [data-route-step]")).toHaveCount(1);
  for (let x = 1; x <= 4; x++)
    await page.locator(`#board [data-x="${x}"][data-y="0"]`).click();
  await expect(page.locator(".command-panel")).toContainText("this unit has 3");
  await expect(page.locator("#board [data-route-step]")).toHaveCount(4);
  await page
    .getByRole("button", { name: "Cancel movement", exact: true })
    .click();
  await expect(page.locator("#board [data-route-step]")).toHaveCount(0);
  await expect(page.locator("#action-unit")).toHaveValue("1");
  await expect(
    page.getByRole("button", { name: "Plan movement", exact: true }),
  ).toBeVisible();
  await expect(page.locator("#submit-action")).toHaveCount(0);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("selects a unit and previews destinations without submitting commands", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[0].internal_health = 67;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  const unit = page.locator('#board [data-x="0"][data-y="0"]');
  const empty = page.locator('#board [data-x="1"][data-y="0"]');
  await unit.click();
  await expect(page.getByLabel("Selected unit HP")).toHaveText("HP: 67/100");
  await expect(
    page.getByRole("button", { name: "Plan movement", exact: true }),
  ).toBeVisible();
  await expect(page.locator("#board [data-route-step]")).toHaveCount(0);
  await empty.click();
  await expect(page.getByLabel("Selected unit HP")).toHaveText("HP: 67/100");
  await expect(page.locator("#action-unit")).toHaveValue("1");
  await expect(page.locator("#board [data-route-step]")).toHaveCount(2);
  await expect(
    page.getByRole("button", { name: "Edit route manually" }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator("#board [data-route-step]")).toHaveCount(0);
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("Enter");
  await expect(page.locator("#board [data-route-step]")).toHaveCount(2);
  await page.keyboard.press("Escape");
  await unit.click();
  await expect(
    page
      .getByRole("dialog", { name: "Unit actions" })
      .getByRole("button", { name: "Wait", exact: true }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
});

test("restricts indirect attacks after movement and supports cancelling with Escape", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[0].unit_type = 10;
  state.observation.game_state.battle.value.units[0].ammo = 9;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator(".selection-lists").evaluate((node) => (node.open = true));
  await page.locator("#action-unit").focus();
  await page.locator("#action-unit").selectOption("1");
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  const menu = page.getByRole("dialog", { name: "Unit actions" });
  await expect(
    menu.getByRole("button", { name: "Attack", exact: true }),
  ).toBeEnabled();
  await menu.getByRole("button", { name: "Edit route manually" }).click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await page
    .getByRole("button", { name: "Choose action", exact: true })
    .click();
  await expect(
    menu.getByRole("button", { name: "Attack", exact: true }),
  ).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page.locator("#board [data-route-step]")).toHaveCount(0);
  await expect(page.locator(".command-panel")).toContainText(
    "Movement cancelled",
  );
});

test("keeps inspection available for opponents and used units and announces keyboard planning", async ({
  page,
}) => {
  await connect(page);
  await page.locator('#board [data-x="1"][data-y="1"]').click();
  await expect(page.locator("#inspector")).toContainText("Tile (1, 1)");
  await expect(page.locator("#action-unit")).toHaveValue("");
  await expect(page.locator(".command-panel")).toContainText(
    "Select one of your ready units",
  );
  await page.locator(".selection-lists").evaluate((node) => (node.open = true));
  await page.locator("#action-unit").focus();
  await page.locator("#action-unit").selectOption("1");
  await expect(page.locator("#action-unit")).toBeFocused();
  await page
    .getByRole("button", { name: "Plan movement", exact: true })
    .click();
  await page.locator(".route-editor details summary").click();
  await page.locator("#next-step").selectOption("1,0");
  await expect(page.locator(".route-editor")).toContainText(
    "Destination: (1,0)",
  );
  await page.getByRole("button", { name: "Undo step" }).click();
  await expect(page.locator(".route-editor")).toContainText("Act in place");
  await page
    .getByRole("button", { name: "Choose action", exact: true })
    .click();
  await expect(
    page
      .getByRole("dialog", { name: "Unit actions" })
      .getByRole("button", { name: "Wait", exact: true }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator('#board [data-x="0"][data-y="0"]')).toBeFocused();
  await page
    .getByText("Connection, display, and snapshots", { exact: true })
    .click();
  for (const theme of ["classic", "gruvbox"]) {
    await page.locator("#theme").selectOption(theme);
    for (const appearance of ["light", "dark"]) {
      await page.locator("#appearance").selectOption(appearance);
      await page
        .locator(".selection-lists")
        .evaluate((node) => (node.open = true));
      await page.locator("#action-unit").focus();
      await page.locator("#action-unit").selectOption("1");
      const result = await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa"])
        .analyze();
      expect(result.violations).toEqual([]);
    }
  }
  await page.setViewportSize({ width: 600, height: 900 });
  await expect(page.locator(".command-panel")).toBeVisible();
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[0].used_this_turn = true;
  state.summary.revision = state.observation.revision = 2;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await page.locator("#refresh").click();
  await expect(page.locator("#action-unit option")).toHaveCount(1);
});

test("switches themes, follows system appearance, and persists explicit choices", async ({
  page,
}) => {
  const appearance = page.locator("#appearance");
  const theme = page.locator("#theme");
  await expect(theme.locator("option")).toHaveText(["Classic", "Gruvbox"]);
  await page.emulateMedia({ colorScheme: "light" });
  await appearance.selectOption("system");
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(244, 246, 248)",
  );
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(16, 25, 35)",
  );
  await theme.selectOption("gruvbox");
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(40, 40, 40)",
  );
  await appearance.selectOption("light");
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(251, 241, 199)",
  );
  await page.reload();
  await expect(page.locator("#theme")).toHaveValue("gruvbox");
  await expect(page.locator("#appearance")).toHaveValue("light");
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(251, 241, 199)",
  );
  await connect(page);
  await page.locator("#board .tile").first().click();
  await expect(page.locator("#board .tile.selected")).toHaveCount(1);
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa"])
    .analyze();
  expect(results.violations).toEqual([]);
  await page
    .getByText("Connection, display, and snapshots", { exact: true })
    .click();
  await page.locator("#appearance").selectOption("dark");
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(40, 40, 40)",
  );
  const darkResults = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa"])
    .analyze();
  expect(darkResults.violations).toEqual([]);
  await page.reload();
  await expect(page.locator("#theme")).toHaveValue("gruvbox");
  await expect(page.locator("#appearance")).toHaveValue("dark");
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(40, 40, 40)",
  );
});

test("groups presentation settings under a dedicated UI settings area", async ({
  page,
}) => {
  const group = page.locator("details.ui-settings");
  const summary = group.locator("summary");
  await expect(summary).toHaveText("UI settings");
  await expect(group).toBeVisible();
  // The card stands apart from the settings disclosure, below the match
  // workspace, roster, and emulator reference sections.
  expect(
    await group.evaluate((node) => node.closest(".client-settings")),
  ).toBeNull();
  const reference = page.getByRole("heading", { name: "Emulator reference" });
  const groupBox = await group.boundingBox();
  const referenceBox = await reference.boundingBox();
  expect(groupBox.y).toBeGreaterThan(referenceBox.y);
  await expect(group.getByLabel("Theme")).toBeVisible();
  await expect(group.getByLabel("Appearance")).toBeVisible();
  const animation = group.getByRole("checkbox", {
    name: "Animate board artwork",
  });
  await expect(animation).toBeChecked();
  await expect(group.locator("#ui-scale-value")).toHaveText("100%");
  // Snapshot import and the connection form stay in the disclosure.
  await expect(group.locator("#snapshot")).toHaveCount(0);
  await expect(group.locator("#match-id")).toHaveCount(0);
  await expect(page.locator("#snapshot")).toBeVisible();
  // The card collapses and expands without losing its settings.
  await summary.click();
  await expect(group.getByLabel("Theme")).toBeHidden();
  await summary.click();
  await expect(group.getByLabel("Theme")).toBeVisible();
  // Grouped settings still apply and persist across reloads.
  await group.getByLabel("Appearance").selectOption("dark");
  await expect(page.locator("body")).toHaveCSS(
    "background-color",
    "rgb(16, 25, 35)",
  );
  await animation.uncheck();
  await page.reload();
  await expect(group.getByLabel("Appearance")).toHaveValue("dark");
  await expect(
    group.getByRole("checkbox", { name: "Animate board artwork" }),
  ).not.toBeChecked();
});

test("keeps the interface scale controls in view while zooming", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const increase = page.locator("#ui-scale-increase");
  await increase.scrollIntoViewIfNeeded();
  for (let step = 0; step < 3; step += 1) {
    await increase.click();
    // The card sits at the bottom of the page; each scale-up must leave the
    // controls inside the viewport without manual scrolling.
    await expect
      .poll(
        async () => {
          const box = await increase.boundingBox();
          return box !== null && box.y >= 0 && box.y + box.height <= 844 + 0.5;
        },
        { message: "scale controls stay inside the viewport" },
      )
      .toBe(true);
  }
  await expect(page.locator("#ui-scale-value")).toHaveText("130%");
});

test("scales the whole interface independently, preserves focus, and persists", async ({
  page,
}) => {
  const scale = page.locator("#ui-scale-value");
  const decrease = page.locator("#ui-scale-decrease");
  const increase = page.locator("#ui-scale-increase");
  const reset = page.locator("#ui-scale-reset");
  const tileSize = page.locator("#zoom");

  await expect(scale).toHaveText("100%");
  await tileSize.fill("60");
  for (let step = 0; step < 5; step += 1) await decrease.click();
  await expect(scale).toHaveText("50%");
  await expect(decrease).toBeDisabled();
  const minimumAccessibility = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa"])
    .analyze();
  expect(minimumAccessibility.violations).toEqual([]);

  await increase.focus();
  await page.keyboard.press("Enter");
  await expect(scale).toHaveText("60%");
  await expect(increase).toBeFocused();
  for (let step = 0; step < 13; step += 1) await increase.click();
  await expect(scale).toHaveText("190%");
  await increase.focus();
  await page.keyboard.press("Enter");
  await expect(scale).toHaveText("200%");
  await expect(increase).toBeDisabled();
  await decrease.focus();
  await page.keyboard.press("Enter");
  await expect(scale).toHaveText("190%");
  await expect(decrease).toBeFocused();
  await increase.click();
  await expect(scale).toHaveText("200%");
  await expect(tileSize).toHaveValue("60");
  await expect(reset).toBeVisible();
  const accessibility = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa"])
    .analyze();
  expect(accessibility.violations).toEqual([]);
  expect(
    await page.evaluate(() =>
      document.documentElement.style.getPropertyValue("zoom"),
    ),
  ).toBe("2");
  const maximumAccessibility = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa"])
    .analyze();
  expect(maximumAccessibility.violations).toEqual([]);

  await reset.click();
  await increase.click();
  await increase.click();
  await expect(scale).toHaveText("120%");
  await page.reload();
  await expect(scale).toHaveText("120%");
  expect(
    await page.evaluate(() =>
      document.documentElement.style.getPropertyValue("zoom"),
    ),
  ).toBe("1.2");
  await expect(tileSize).toHaveValue("58");
  await reset.click();
  await expect(scale).toHaveText("100%");
});

test("distinguishes your slot from the active player and toggles visible coordinates", async ({
  page,
}) => {
  await connect(page);
  await expect(page.locator("#perspective")).toContainText(
    "You: Player 1 · one",
  );
  await expect(page.locator("#players .your-player")).toContainText("Player 1");
  await expect(page.locator("#players")).toContainText("CO: Andy");
  await expect(page.locator("#board .coords").first()).toBeHidden();
  await page.getByLabel("Coordinates", { exact: true }).check();
  await expect(page.locator("#board .coords").first()).toBeVisible();
  const changed = structuredClone(fixture);
  changed.observation.game_state.battle.value.active_player_slot = 2;
  await page.route("**/state", (route) => route.fulfill({ json: changed }));
  await page.locator("#refresh").click();
  await expect(page.locator("#players .active-player")).toContainText(
    "Player 2",
  );
  await expect(page.locator("#board-turn")).toContainText("Player 2’s turn");
  await expect(page.locator("#board-turn")).toContainText("Not your turn");
  await expect(page.locator("#players .your-player")).toContainText("Player 1");
  await expect(
    page.locator("#board button[data-your-unit='true']"),
  ).toHaveCount(1);
});

test("fits a full board, responds to resize, and preserves keyboard selection", async ({
  page,
}) => {
  const large = structuredClone(fixture);
  large.observation.game_state.battle.value.units[0].used_this_turn = true;
  const map = large.observation.game_state.battle.value.map;
  map.width = 16;
  map.height = 15;
  map.tiles = Array.from({ length: 240 }, (_, i) => ({
    ...map.tiles[0],
    x: i % 16,
    y: Math.floor(i / 16),
  }));
  await upload(page, large);
  await expect(page.locator("#board .tile")).toHaveCount(240);
  const initial = Number(await page.locator("#zoom").inputValue());
  expect(initial).toBeGreaterThan(36);
  const board = await page.locator("#board").boundingBox();
  const viewport = await page.locator("#map-scroll").boundingBox();
  expect(board.width).toBeLessThanOrEqual(viewport.width);
  expect(board.height).toBeGreaterThan(600);
  expect(
    await page
      .locator("#map-scroll")
      .evaluate((e) => e.scrollHeight <= e.clientHeight),
  ).toBe(true);
  await page.locator("#board .tile").first().click();
  await page.setViewportSize({ width: 900, height: 960 });
  await expect(page.locator("#zoom")).toHaveValue("36");
  const tileBounds = await page.locator("#board .tile").first().boundingBox();
  const healthBounds = await page
    .locator("#board .unit-health")
    .first()
    .boundingBox();
  expect(healthBounds.x).toBeGreaterThanOrEqual(tileBounds.x);
  expect(healthBounds.x + healthBounds.width).toBeLessThanOrEqual(
    tileBounds.x + tileBounds.width,
  );
  expect(healthBounds.y + healthBounds.height).toBeLessThanOrEqual(
    tileBounds.y + tileBounds.height,
  );
  await expect(page.locator("#board .tile").first()).toBeFocused();
  await page.keyboard.press("ArrowRight");
  await expect(page.locator("#inspector")).toContainText("Tile (1, 0)");
  await page.locator("#zoom").fill("60");
  await expect(page.locator("#fit-map")).toHaveAttribute(
    "aria-pressed",
    "false",
  );
  await page.locator("#fit-map").click();
  await expect(page.locator("#zoom")).toHaveValue("36");
  await page.setViewportSize({ width: 1280, height: 960 });
  await expect(page.locator("#zoom")).toHaveValue(String(initial));
});

test("shows explicit unknown names and snapshot perspective", async ({
  page,
}) => {
  const unknown = structuredClone(fixture);
  unknown.summary.slots[0].display_name = null;
  unknown.observation.game_state.battle.value.players[0].co_id = 255;
  await upload(page, unknown);
  await expect(page.locator("#perspective")).toContainText(
    "no authenticated player perspective",
  );
  await expect(page.locator("#players")).toContainText("Unknown player");
  await expect(page.locator("#players")).toContainText("Unknown CO (ID 255)");
  await expect(page.locator("#players .your-player")).toHaveCount(0);
});

test("refreshes the restored board and explains rollback after a failed action", async ({
  page,
}) => {
  await connect(page);
  await page.route("**/v1/matches/*/state", async (route) => {
    const response = await route.fetch();
    const state = await response.json();
    // Rollback advances the revision while restoring the original board/turn.
    state.observation.game_state.battle = structuredClone(
      fixture.observation.game_state.battle,
    );
    await route.fulfill({ response, json: state });
  });
  await page.route("**/commands/*", async (route) => {
    const response = await route.fetch();
    const result = await response.json();
    await route.fulfill({
      response,
      json: {
        ...result,
        status: "rolled_back",
        error: {
          contract_version: 1,
          code: "recovery_required",
          message: "Navigation failed; restored the recovery checkpoint",
          retryable: false,
          details: { navigation_message: "Timed out waiting for Drop cursor" },
        },
      },
    });
  });
  await page.getByRole("button", { name: "End turn", exact: true }).click();
  await page.locator("#submit-action").click();
  await expect(page.locator(".command-result")).toContainText(
    "Command status: rolled_back",
  );
  await expect(page.locator(".activity-message")).toContainText(
    "changes were undone",
  );
  await expect(page.locator("#boundary")).toContainText("Revision 2 ·");
  await expect(page.locator("#players")).toContainText(
    "Player 1 · one · You · Active",
  );
  await expect(page.locator('#board [data-x="0"][data-y="0"]')).toHaveAttribute(
    "aria-label",
    /Infantry.*ready/,
  );
});

test("renders a local sprite pack and retains keyboard inspection", async ({
  page,
}) => {
  const atlas = `atlas-${"a".repeat(64)}.png`;
  const region = { x: 0, y: 0, width: 16, height: 32 };
  await page.route("**/client-sprites/manifest.json", (route) =>
    route.fulfill({
      json: {
        kind: "aw2-client-sprites",
        version: 1,
        atlas,
        width: 16,
        height: 32,
        terrain: { "1:0": region, "6:1": region, "6:2": region },
        units: {
          "1:1": { ...region, height: 16 },
          "1:2": { ...region, height: 16 },
        },
      },
    }),
  );
  await page.route(`**/client-sprites/${atlas}`, (route) =>
    route.fulfill({
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="32"><rect width="16" height="32" fill="#508060"/></svg>',
    }),
  );
  await connect(page);
  await expect(page.locator(".sprite-terrain")).toHaveCount(4);
  await expect(page.locator(".sprite-unit")).toHaveCount(2);
  await expect(page.locator(".sprite-setup")).toHaveCount(0);
  await page.locator("#board .tile").first().click();
  await page.keyboard.press("ArrowRight");
  await expect(page.locator("#inspector")).toContainText("Tile (1, 0)");
  await expect(page.locator('#board [data-x="1"][data-y="0"]')).toBeFocused();
});

test("animates smoke above an owned factory and stops for reduced motion", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  Object.assign(battle.map.tiles[2], { terrain_class: 14, owner_slot: 1 });
  Object.assign(battle.map.tiles[3], { terrain_class: 14, owner_slot: 0 });
  battle.units[0].y = 1;
  const atlas = `atlas-${"a".repeat(64)}.png`;
  const terrain = { x: 0, y: 0, width: 16, height: 32 };
  const frame = { ...terrain, height: 16 };
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await page.route("**/client-sprites/manifest.json", (route) =>
    route.fulfill({
      json: {
        kind: "aw2-client-sprites",
        version: 1,
        atlas,
        width: 16,
        height: 32,
        terrain: {
          "6:1": terrain,
          "1:0": terrain,
          "14:0": terrain,
          "14:1": terrain,
        },
        units: { "1:1": frame, "1:2": frame },
        factory_smoke: {
          frames_per_phase: 20,
          frames: [frame, { ...frame, y: 16 }],
        },
      },
    }),
  );
  await page.route(`**/client-sprites/${atlas}`, (route) =>
    route.fulfill({
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="32"><rect width="16" height="32" fill="#508060"/></svg>',
    }),
  );
  await connect(page);
  const tile = (x, y) => page.locator(`#board [data-x="${x}"][data-y="${y}"]`);
  const smoke = tile(0, 0).locator(".sprite-factory-smoke");
  await expect(smoke).toBeVisible();
  await expect(tile(0, 1).locator(".sprite-unit")).toBeVisible();
  await expect(page.locator(".sprite-factory-smoke")).toHaveCount(1);
  const phase = () =>
    smoke.evaluate((node) => getComputedStyle(node).backgroundPositionY);
  const initialPhase = await phase();
  await expect.poll(phase).not.toBe(initialPhase);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(smoke).toHaveCount(0);
  await expect(tile(0, 1).locator(".sprite-terrain")).toBeVisible();
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await expect(smoke).toBeVisible();
  battle.map.tiles[2].owner_slot = 0;
  state.summary.revision = state.observation.revision = 2;
  await page.locator("#refresh").click();
  await expect(page.locator(".sprite-factory-smoke")).toHaveCount(0);
});

test("clicking a distant destination builds a route without emulator input", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.map.width = 4;
  battle.map.height = 1;
  battle.map.tiles = Array.from({ length: 4 }, (_, x) => ({
    x,
    y: 0,
    terrain_class: 1,
    graphical_tile_id: 1,
    owner_slot: 0,
  }));
  battle.units = [battle.units[0]];
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await page.locator("#match-id").fill(fixture.summary.match_id);
  await page.locator("#token").fill(token);
  await page.locator("#connect button").click();
  await expect(page.locator("#board .tile")).toHaveCount(4);
  await page.locator('#board [data-x="0"]').click();
  await page.locator('#board [data-x="3"]').click();
  await expect(page.locator("#board [data-route-step]")).toHaveCount(4);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
  await page.getByRole("button", { name: "Edit route manually" }).click();
  await page.getByRole("button", { name: "Undo step" }).click();
  await expect(page.locator("#board [data-route-step]")).toHaveCount(3);
});

for (const kind of ["move_wait", "move_attack"]) {
  test(`context menu previews and commits ${kind}`, async ({
    page,
    request,
  }) => {
    await connect(page);
    await page.locator('#board [data-x="0"][data-y="0"]').click();
    await page.locator('#board [data-x="1"][data-y="0"]').click();
    const menu = page.getByRole("dialog", { name: "Unit actions" });
    await expect(menu).toBeVisible();
    const requests = [];
    page.on("request", (req) => {
      if (req.url().endsWith("/commands") && req.method() === "POST")
        requests.push(req.postDataJSON());
    });
    if (kind === "move_attack") {
      await menu.getByRole("button", { name: "Attack", exact: true }).click();
      await expect(
        page.locator('#board [data-x="1"][data-y="1"]'),
      ).toBeFocused();
      await expect(page.locator('#board [data-x="1"][data-y="1"]')).toHaveClass(
        /attackable/,
      );
      await page.keyboard.press("Enter");
      await expect(page.locator("#attack-damage-preview")).toBeVisible();
      await page.keyboard.press("Enter");
    } else
      await menu
        .getByRole("button", { name: "Move & Wait", exact: true })
        .click();
    await expect(page.locator(".command-result")).toContainText(
      "Command status: completed",
    );
    expect(requests).toHaveLength(1);
    expect(requests[0].action.kind).toBe(kind);
    expect(requests[0].action.path).toEqual([
      { contract_version: 1, x: 1, y: 0 },
    ]);
    expect((await (await request.get("/__test/stats")).json()).commands).toBe(
      1,
    );
  });
}

for (const moved of [false, true]) {
  test(`keeps all attack targets clickable on a narrow board, moved=${moved}`, async ({
    page,
    request,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    const enemy = battle.units[1];
    if (!moved) enemy.x = 0;
    const other = {
      ...enemy,
      reference: 66,
      unit_slot: 2,
      x: moved ? 2 : 1,
      y: 0,
    };
    battle.units.push(other);
    battle.map.width = 3;
    for (const y of [0, 1])
      battle.map.tiles.push({ ...battle.map.tiles[1], x: 2, y });
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page, 6);

    const tile = ({ x, y }) =>
      page.locator(`#board [data-x="${x}"][data-y="${y}"]`);
    const origin = tile({ x: 0, y: 0 });
    const destination = moved ? tile({ x: 1, y: 0 }) : origin;
    await origin.click();
    await destination.click();
    const menu = page.getByRole("dialog", { name: "Unit actions" });
    const attack = menu.getByRole("button", { name: "Attack", exact: true });
    await attack.click();
    await expect(menu).toHaveCount(0);
    await expect(
      page.getByText("Choose an ATTACK-marked enemy to preview damage."),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel target selection" }).click();
    await expect(menu).toBeVisible();
    await attack.click();
    await expect(tile(enemy)).toBeFocused();
    for (const target of [enemy, other]) {
      await expect(tile(target)).toHaveAttribute(
        "data-attackable-enemy",
        "true",
      );
      await tile(target).click({ trial: true });
    }
    await tile(other).click();
    await expect(
      page.getByRole("dialog", { name: "Attack enemy" }),
    ).toBeVisible();
    await expect(page.locator("#attack-damage-preview")).toBeVisible();
    expect((await (await request.get("/__test/stats")).json()).commands).toBe(
      0,
    );
  });
}

test("context menu cancellation returns through target, destination, and unit selection", async ({
  page,
  request,
}) => {
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  const menu = page.getByRole("dialog", { name: "Unit actions" });
  await menu.getByRole("button", { name: "Attack", exact: true }).click();
  await page.keyboard.press("Escape");
  await expect(
    menu.getByRole("button", { name: "Move & Wait", exact: true }),
  ).toBeVisible();
  await menu.getByRole("button", { name: "Back", exact: true }).click();
  await expect(menu).toHaveCount(0);
  await expect(page.locator("#board [data-route-step]")).toHaveCount(0);
  await expect(page.locator('#board [data-x="0"][data-y="0"]')).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator("#action-unit")).toHaveValue("");
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

for (const scale of [100, 200]) {
  test(`context menu supports keyboard and narrow placement at ${scale}% scale`, async ({
    page,
    request,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    for (let current = 100; current < scale; current += 10)
      await page.locator("#ui-scale-increase").click();
    await connect(page);
    const origin = page.locator('#board [data-x="0"][data-y="0"]');
    const destination = page.locator('#board [data-x="1"][data-y="0"]');
    await origin.click();
    await destination.click();
    const menu = page.getByRole("dialog", { name: "Unit actions" });
    await expect(
      menu.getByRole("button", { name: "Move & Wait", exact: true }),
    ).toBeFocused();
    await page.keyboard.press("ArrowDown");
    await expect(
      menu.getByRole("button", { name: "Attack", exact: true }),
    ).toBeFocused();
    const rect = await menu.boundingBox();
    expect(rect.x).toBeGreaterThanOrEqual(0);
    expect(rect.x + rect.width).toBeLessThanOrEqual(390);
    expect(rect.y + rect.height).toBeLessThanOrEqual(844);
    if (scale === 100)
      await page
        .locator('#board [data-x="0"][data-y="1"]')
        .click({ button: "right" });
    else await page.keyboard.press("Escape");
    await expect(menu).toHaveCount(0);
    expect((await (await request.get("/__test/stats")).json()).commands).toBe(
      0,
    );
  });
}

test("context menu submits Capture directly from an eligible observed property", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.map.tiles.find((t) => t.x === 1 && t.y === 0).terrain_class = 6;
  battle.map.tiles.find((t) => t.x === 1 && t.y === 0).owner_slot = 2;
  battle.properties.push({ x: 1, y: 0, terrain_class: 6, owner_slot: 2 });
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  const capture = page
    .getByRole("dialog", { name: "Unit actions" })
    .getByRole("button", { name: "Capture", exact: true });
  await expect(capture).toBeEnabled();
  await page.unroute("**/state");
  const command = page.waitForRequest(
    (req) => req.url().endsWith("/commands") && req.method() === "POST",
  );
  await capture.click();
  expect((await command).postDataJSON().action.kind).toBe("move_capture");
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
});

test("moving an APC then choosing Unload immediately highlights drop tiles", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.units[0].unit_type = 7;
  battle.units[0].cargo_references = [3];
  battle.units.push({
    ...battle.units[0],
    reference: 3,
    unit_slot: 3,
    unit_type: 1,
    embarked: true,
    used_this_turn: true,
    cargo_references: [],
  });
  state.observation.unit_identities.push({
    reference: 3,
    identity_id: "4",
    generation: 1,
  });
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await page.route("**/v1/capabilities", async (route) => {
    const response = await route.fetch();
    const capabilities = await response.json();
    capabilities.actions.push({
      contract_version: 1,
      name: "unload",
      implemented: true,
      available: true,
      verification: "synthetic",
      unavailable_reason: null,
    });
    await route.fulfill({ response, json: capabilities });
  });
  await connect(page);
  const drop = page.locator('#board [data-x="0"][data-y="0"]');
  await drop.click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  const menu = page.getByRole("dialog", { name: "Unit actions" });
  await menu.getByRole("button", { name: "Unload", exact: true }).click();
  await expect(menu).toBeHidden();
  await expect(drop).toHaveAttribute("data-drop-target", "true");
  await expect(page.locator("#board [data-drop-target]")).toHaveCount(1);
  const highlight = drop.locator(".range-overlay");
  await expect(highlight).toHaveClass("range-overlay drop-range");
  await expect(highlight).toHaveCSS("border-top-color", "rgb(255, 205, 52)");
  await expect(highlight).toHaveCSS("border-top-style", "dashed");
  await expect(drop).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(drop).toHaveAttribute("data-drop-selected", "D1");
  await expect(highlight).toHaveCSS("border-top-style", "solid");
  await expect(
    menu.getByRole("heading", { name: "Confirm unload" }),
  ).toBeVisible();
  await expect(menu).toHaveCSS("position", "fixed");
  const submit = menu.getByRole("button", { name: "Unload selected cargo" });
  await expect(submit).toBeInViewport();
  await expect(submit).toBeFocused();
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
  await page.unroute("**/state");
  const command = page.waitForRequest(
    (req) => req.url().endsWith("/commands") && req.method() === "POST",
  );
  await submit.click();
  expect((await command).postDataJSON().action).toEqual({
    contract_version: 1,
    kind: "unload",
    transport_id: "1",
    path: [{ contract_version: 1, x: 1, y: 0 }],
    drops: [
      {
        contract_version: 1,
        unit_id: "4",
        destination: { contract_version: 1, x: 0, y: 0 },
      },
    ],
  });
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
});

test("keeps feedback by the board and blocks repeated input while a receipt is pending", async ({
  page,
  request,
}) => {
  await connect(page);
  let release;
  const held = new Promise((resolve) => {
    release = resolve;
  });
  await page.route("**/v1/matches/*/commands", async (route) => {
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  });
  try {
    const unit = page.locator('#board [data-x="0"][data-y="0"]');
    await unit.click();
    await unit.click();
    await page
      .getByRole("dialog", { name: "Unit actions" })
      .getByRole("button", { name: "Wait", exact: true })
      .evaluate((button) => {
        button.click();
        button.click();
      });
    await expect(page.locator(".board-column .command-result")).toContainText(
      "Command status: submitting",
    );
    await expect(
      page.getByRole("button", { name: "End turn", exact: true }),
    ).toBeDisabled();
    await expect(page.locator(".action-progress")).toBeVisible();
    await expect(page.locator(".action-progress")).toContainText(
      "Sending Wait",
    );
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await page.locator('#board [data-x="1"][data-y="1"]').click();
    await expect(page.locator("#inspector")).toContainText("Tile (1, 1)");
    expect((await (await request.get("/__test/stats")).json()).commands).toBe(
      1,
    );
  } finally {
    release();
  }
  await expect(page.locator(".board-column .command-result")).toContainText(
    "Command status: completed",
  );
  await expect(page.locator(".action-progress")).toBeHidden();
  await page.unroute("**/v1/matches/*/commands");
});

for (const width of [1280, 390]) {
  test(`keeps the board steady while gameplay notices change at ${width}px`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 960 });
    // Make both fixture units controllable so two moves can be made in one turn.
    await page.route("**/v1/matches/*/state", async (route) => {
      const response = await route.fetch();
      const state = await response.json();
      state.observation.game_state.battle.value.units[1].army_slot = 1;
      await route.fulfill({ response, json: state });
    });
    await connect(page);
    const tiles = page.locator("#board");
    const progress = page.locator(".action-progress");
    const recovery = page.getByRole("region", { name: "Gameplay recovery" });
    const geometry = () =>
      tiles.evaluate((el) => {
        const { x, y, width, height } = el.getBoundingClientRect();
        return { x: x + window.scrollX, y: y + window.scrollY, width, height };
      });
    const expectBelow = async (notice) => {
      await expect(notice).toBeVisible();
      const board = await tiles.boundingBox();
      expect((await notice.boundingBox()).y).toBeGreaterThanOrEqual(
        board.y + board.height,
      );
    };
    const commandStatus = "**/v1/matches/*/commands/*";
    for (const row of [0, 1]) {
      let finish;
      const released = new Promise((resolve) => {
        finish = resolve;
      });
      let issuedRunning = false;
      await page.route(commandStatus, async (route) => {
        const response = await route.fetch();
        if (!issuedRunning) {
          issuedRunning = true;
          const result = await response.json();
          await route.fulfill({
            json: { ...result, status: "running", resulting_revision: null },
          });
        } else {
          await released;
          await route.fulfill({ response });
        }
      });
      try {
        const tile = (x) =>
          page.locator(`#board [data-x="${x}"][data-y="${row}"]`);
        await tile(row).click();
        await tile(1 - row).click();
        const before = await geometry();
        await page
          .getByRole("button", { name: "Move & Wait", exact: true })
          .click();
        await expect(progress).toContainText("Executing Move & Wait");
        await expect(recovery.getByRole("status")).toContainText(
          "Gameplay is paused",
        );
        await expectBelow(progress);
        await expectBelow(recovery);
        expect(await geometry()).toEqual(before);
        finish();
        await expect(page.locator(".command-result")).toContainText(
          "Command status: completed",
        );
        await expect(progress).toBeHidden();
        await expect(recovery).toHaveCount(0);
        expect(await geometry()).toEqual(before);
      } finally {
        finish();
        await page.unroute(commandStatus);
      }
    }
  });
}

test("distinguishes translucent movement, red attack coverage, and dashed enemy threats", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.map.tiles.forEach((tile) => {
    tile.terrain_class = 7;
    tile.owner_slot = 0;
  });
  battle.properties = [];
  battle.units.forEach((unit) => {
    unit.unit_type = 21;
    unit.ammo = 9;
  });
  // Leave the diagonal tile free so it is both reachable and in firing range.
  battle.units = battle.units.slice(0, 1);
  state.observation.unit_identities = state.observation.unit_identities.filter(
    (identity) => identity.reference === battle.units[0].reference,
  );
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  const movement = page.locator("#board .movement-range").first();
  await expect(movement).toBeVisible();
  await expect(movement).toHaveCSS("border-top-style", "solid");
  await expect(movement).toHaveCSS("border-top-color", "rgb(23, 23, 23)");
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator("#zoom").fill("36");
    await expect(movement).toHaveCSS(
      "background-color",
      "rgba(45, 226, 176, 0.35)",
    );
    await expect(movement).toBeVisible();
  }
  await page.setViewportSize({ width: 1280, height: 960 });
  await expect(movement).toHaveCSS("background-image", "none");
  expect(
    await movement.evaluate((e) => getComputedStyle(e).boxShadow),
  ).toContain("rgb(45, 226, 176)");
  await expect(page.getByLabel("Range legend")).toContainText(
    "Movement · translucent turquoise",
  );
  await page
    .getByRole("button", { name: "Show attack range", exact: true })
    .click();
  const attack = page.locator("#board .firing-range").first();
  await expect(attack).toBeVisible();
  await expect(attack).toHaveCSS("background-color", "rgba(232, 65, 76, 0.65)");
  await expect(attack).toHaveCSS("border-top-style", "solid");
  const overlap = page.locator("#board .movement-range.firing-range").first();
  await expect(overlap).toHaveCSS(
    "background-color",
    "rgba(232, 65, 76, 0.65)",
  );
  expect(
    await overlap.evaluate((e) => getComputedStyle(e).boxShadow),
  ).toContain("rgb(45, 226, 176)");
  await expect(page.getByLabel("Range legend")).toContainText(
    "Attack · solid red border",
  );
  // An observed enemy supplies threat coverage independently of selected attacks.
  battle.units.push({
    ...battle.units[0],
    reference: 2,
    army_slot: 2,
    unit_type: 22,
    x: 1,
    y: 1,
  });
  state.summary.revision = state.observation.revision = 2;
  await page.locator("#refresh").click();
  await page.getByLabel("Show enemy threat area").check();
  const threat = page.locator("#board .threat-range").first();
  await expect(threat).toHaveCSS("background-color", "rgba(232, 65, 76, 0.65)");
  await expect(threat).toHaveCSS("border-top-style", "dashed");
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  const threatenedMove = page
    .locator("#board .movement-range.threat-range")
    .first();
  await expect(threatenedMove).toBeVisible();
  await expect(threatenedMove).toHaveCSS("border-top-style", "dashed");
  expect(
    await threatenedMove.evaluate((e) => getComputedStyle(e).boxShadow),
  ).toContain("rgb(45, 226, 176)");
});

test("does not offer Join into full-health Infantry but accepts a damaged used partner", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture),
    battle = state.observation.game_state.battle.value;
  battle.units[1] = {
    ...battle.units[0],
    reference: 2,
    unit_slot: 2,
    x: 1,
    y: 0,
  };
  state.observation.unit_identities[1].reference = 2;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await page.route("**/v1/capabilities", async (route) => {
    const value = await (await route.fetch()).json();
    value.actions.push({
      contract_version: 1,
      name: "join",
      implemented: true,
      available: true,
      verification: "synthetic",
      unavailable_reason: null,
    });
    await route.fulfill({ json: value });
  });
  await connect(page);
  const source = page.locator('#board [data-x="0"][data-y="0"]'),
    partner = page.locator('#board [data-x="1"][data-y="0"]');
  await source.click();
  await partner.click();
  await expect(
    page.getByRole("button", { name: "Join", exact: true }),
  ).toHaveCount(0);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
  battle.units[1].internal_health = 50;
  battle.units[1].used_this_turn = true;
  state.summary.revision = state.observation.revision = 2;
  await page.locator("#refresh").click();
  await source.click();
  await partner.click();
  await expect(
    page
      .getByRole("dialog", { name: "Unit actions" })
      .getByRole("button", { name: "Join", exact: true }),
  ).toBeEnabled();
});

test("makes immediate action rejections visible and dismissible without stealing focus", async ({
  page,
}) => {
  await connect(page);
  diagnostics.get(page).expectedActionRejection = true;
  await page.route("**/v1/matches/*/commands", (route) =>
    route.fulfill({
      status: 409,
      json: {
        error: { message: "The match changed. Refresh before trying again." },
      },
    }),
  );
  await page.getByRole("button", { name: "End turn", exact: true }).click();
  await page.locator("#submit-action").click();
  const toast = page.locator(".game-toast");
  await expect(toast).toContainText("End turn could not be executed");
  await expect(toast).toContainText("The match changed.");
  await expect(
    toast.getByRole("button", { name: "Refresh board" }),
  ).toBeVisible();
  await toast.getByRole("button", { name: /Dismiss/ }).click();
  await expect(toast).toHaveCount(0);
});

test("keeps the acting unit distinct while inspecting and targeting elsewhere", async ({
  page,
}) => {
  await connect(page);
  const source = page.locator('#board [data-x="0"][data-y="0"]'),
    dest = page.locator('#board [data-x="1"][data-y="0"]');
  await source.click();
  await expect(source).toHaveAttribute("data-acting-unit", "true");
  await expect(source.locator(".acting-unit-marker")).toBeVisible();
  await page.keyboard.press("ArrowRight");
  await expect(source).toHaveAttribute("data-acting-unit", "true");
  await dest.click();
  await expect(source).toHaveAttribute("data-acting-unit", "true");
  await page
    .getByRole("dialog", { name: "Unit actions" })
    .getByRole("button", { name: "Attack", exact: true })
    .click();
  await expect(source).toHaveAttribute("data-acting-unit", "true");
  await page.keyboard.press("Escape");
  await page.keyboard.press("Escape");
  await page.keyboard.press("Escape");
  await expect(page.locator("[data-acting-unit]")).toHaveCount(0);
});

for (const type of [7, 20, 23, 22])
  test(`marks cargo on transport type ${type} and clears it after unloading`, async ({
    page,
  }) => {
    const state = structuredClone(fixture),
      battle = state.observation.game_state.battle.value;
    battle.units[0].unit_type = type;
    battle.units[0].cargo_references = [2];
    battle.units.push({
      ...battle.units[0],
      unit_type: 1,
      reference: 2,
      unit_slot: 2,
      embarked: true,
      cargo_references: [],
    });
    state.observation.unit_identities.push({
      reference: 2,
      identity_id: "3",
      generation: 1,
    });
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page);
    const transport = page.locator('#board [data-x="0"][data-y="0"]');
    await expect(transport.locator(".cargo-badge")).toHaveText("C1");
    await expect(transport).toHaveAccessibleName(
      /loaded transport, 1 passenger aboard/,
    );
    battle.units[0].cargo_references = [];
    battle.units[2].embarked = false;
    battle.units[2].x = 1;
    state.summary.revision = state.observation.revision = 2;
    await page.locator("#refresh").click();
    await expect(transport.locator(".cargo-badge")).toHaveCount(0);
  });

test("flashes low ammunition on the unit tile and reports it accessibly", async ({
  page,
}) => {
  const state = structuredClone(fixture),
    battle = state.observation.game_state.battle.value;
  battle.units[0].unit_type = 5; // Tank: nine rounds of ammunition.
  battle.units[0].ammo = 4;
  battle.units[1].unit_type = 5;
  battle.units[1].ammo = 9;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  const tile = page.locator('#board [data-x="0"][data-y="0"]');
  const badge = tile.locator(".ammo-warning");
  await expect(badge).toHaveText("▮4");
  await expect(tile).toHaveAccessibleName(/low ammo, 4 of 9/);
  await expect(
    badge.evaluate((element) => getComputedStyle(element).animationName),
  ).resolves.toBe("ammo-warning-flash");

  battle.units[0].ammo = 9;
  state.summary.revision = state.observation.revision = 2;
  await page.locator("#refresh").click();
  await expect(badge).toHaveCount(0);

  battle.units[0].unit_type = 10; // Artillery has no unlimited secondary weapon.
  battle.units[0].ammo = 0;
  state.summary.revision = state.observation.revision = 3;
  await page.locator("#refresh").click();
  await expect(tile.locator(".ammo-warning")).toHaveText("▯0");
  await expect(tile.locator(".ammo-warning")).toHaveAttribute(
    "data-ammo-empty",
  );
  await expect(tile).toHaveAccessibleName(/out of ammunition, 0 of 9/);

  battle.units[0].unit_type = 5;
  battle.units[0].ammo = 4;
  battle.units[1].ammo = 4;
  battle.fog_enabled = { status: "available", value: true, reasons: [] };
  state.summary.revision = state.observation.revision = 4;
  await page.locator("#refresh").click();
  await expect(
    page.locator('#board [data-x="1"][data-y="1"] .ammo-warning'),
  ).toHaveCount(0);
  await expect(tile.locator(".ammo-warning")).toHaveText("▮4");
  battle.fog_enabled.value = false;
  state.summary.revision = state.observation.revision = 5;
  await page.locator("#refresh").click();

  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(
    badge.evaluate((element) => getComputedStyle(element).animationName),
  ).resolves.toBe("none");
  await page.emulateMedia({ reducedMotion: "no-preference" });

  // The badge stays inside its tile at the smallest supported interface scale.
  await page.locator("#zoom").fill("36");
  const tileBounds = await tile.boundingBox();
  const badgeBounds = await badge.boundingBox();
  expect(badgeBounds).not.toBeNull();
  expect(badgeBounds.x).toBeGreaterThanOrEqual(tileBounds.x);
  expect(badgeBounds.x + badgeBounds.width).toBeLessThanOrEqual(
    tileBounds.x + tileBounds.width,
  );
  expect(badgeBounds.y).toBeGreaterThanOrEqual(tileBounds.y);
  expect(badgeBounds.y + badgeBounds.height).toBeLessThanOrEqual(
    tileBounds.y + tileBounds.height,
  );
  await page.locator("#zoom").fill("90");

  await tile.click();
  await expect(page.locator("#inspector")).toContainText("4/9 · low");
});

test("announces a new own turn without stealing focus or repeating on refresh/reconnect", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture),
    battle = state.observation.game_state.battle.value;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await expect(page.locator(".toast-turn")).toHaveCount(0);
  battle.active_player_slot = 2;
  state.summary.revision = state.observation.revision = 2;
  await page.locator("#refresh").click();
  const tile = page.locator('#board [data-x="0"][data-y="0"]');
  await tile.focus();
  battle.active_player_slot = 1;
  battle.day = 2;
  state.summary.revision = state.observation.revision = 3;
  await request.post("/__test/advance");
  await expect(page.locator(".toast-turn")).toContainText("Your turn");
  await expect(page.locator("#board-turn")).toContainText("Your turn");
  await expect(page.locator("#board-turn")).toContainText("Day 2");
  await expect(tile).toBeFocused();
  await expect(page.locator(".toast-turn")).toContainText("Day 2");
  await page.getByRole("button", { name: "Dismiss Your turn" }).click();
  await page.locator("#refresh").click();
  await expect(page.locator(".toast-turn")).toHaveCount(0);
  await page.locator("#disconnect").click();
  await connect(page);
  await expect(page.locator(".toast-turn")).toHaveCount(0);
});

test(
  "announces committed powers and keeps each player's active power visible",
  async ({ page, request }) => {
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page);
    const toast = page.locator(".toast-power");
    const overlay = page.locator(".power-activation-overlay");
    const badge = (slot) =>
      page.locator(`.hud-player.player-${slot} .hud-active-power`);
    const advance = async () => {
      state.observation.revision = ++state.summary.revision;
      await request.post("/__test/advance");
    };
    const tile = page.locator('#board [data-x="0"][data-y="0"]');
    await tile.focus();
    await page.emulateMedia({ reducedMotion: "no-preference" });
    battle.players[0].active_power = 1;
    await advance();
    await expect(toast).toHaveText(/CO Power activated.*Andy · Player 1/);
    await expect(overlay).toHaveCSS("animation-name", "power-overlay");
    await expect(overlay).toHaveCSS("pointer-events", "none");
    await expect(tile).toBeFocused();
    // The overlay stays for the full power-overlay animation before clearing.
    await expect(overlay).toHaveCount(0, { timeout: 9_000 });
    await expect(badge(1)).toContainText("CO Power active");
    await page
      .getByRole("button", { name: "Dismiss CO Power activated" })
      .click();
    battle.players[0].funds = 12345;
    state.observation.revision = ++state.summary.revision;
    await page.locator("#refresh").click();
    await expect(page.locator(".hud-player.player-1 .hud-funds")).toContainText(
      "12,345",
    );
    await expect(toast).toHaveCount(0);

    await page.emulateMedia({ reducedMotion: "reduce" });
    battle.active_player_slot = 2;
    battle.players[1].active_power = 2;
    await advance();
    await expect(toast).toHaveCount(1);
    await expect(toast).toHaveText(/Super Power activated.*Max · Player 2/);
    await expect(overlay).toHaveCSS("animation-name", "none");
    await expect(overlay.locator(".power-activation-banner")).toHaveCSS(
      "animation-name",
      "none",
    );
    await expect(badge(1)).toContainText("CO Power active");
    await expect(badge(2)).toContainText("Super Power active");

    battle.players[0].active_power = 0;
    await advance();
    await expect(badge(1)).toHaveCount(0);
    await expect(badge(2)).toBeVisible();
    await page.locator("#disconnect").click();
    // Reconnecting with a power already active restores the badge without a toast.
    battle.active_player_slot = 1;
    await connect(page);
    await expect(badge(2)).toBeVisible();
    await expect(toast).toHaveCount(0);
    await expect(overlay).toHaveCount(0);
  },
  { timeout: 30_000 },
);

test(
  "plays a CO cut-in for the local player's activation when portrait artwork exists",
  async ({ page, request }) => {
    // A synthetic 64x64 atlas with a 48x48 native CO portrait for CO 1.
    const atlasPng = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAABH0lEQVR4nO3PkaKDAAAF0GAQBIMgCIJBMAiCQRAMgiAIgsEgCIJBMAgGQTAYBEEQBMEgCILBIAiCIAiCIBgEQRAE7xPeD9zzB4cgCGK325EkSVHUfr+naZphGJZlOY47HA48zx+PR0EQRFE8nU6SJMmyfD6fFUVRVVXTNF3XDcO4XC7X69U0TcuybNu+3W6O49zvd9d1H4+H53m+7z+fz9frFQRBGIZRFMVxnCRJmqbv9zvLsjzPi6L4fD7f77csy6qq6rpumqZt267r+r4fhmEcx9/vN03TPM/Lsqzrum0bgQACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAgj8F/gDmnuhWk7edLMAAAAASUVORK5CYII=",
      "base64",
    );
    await page.route("**/client-sprites/manifest.json", (route) =>
      route.fulfill({
        json: {
          kind: "aw2-client-sprites",
          version: 1,
          atlas: `atlas-${"c".repeat(64)}.png`,
          width: 64,
          height: 64,
          units: {},
          terrain: {},
          portraits: { 1: { x: 0, y: 0, width: 48, height: 48 } },
        },
      }),
    );
    await page.route("**/client-sprites/atlas-*.png", (route) =>
      route.fulfill({ contentType: "image/png", body: atlasPng }),
    );
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await connect(page);
    const tile = page.locator('#board [data-x="0"][data-y="0"]');
    await tile.focus();
    battle.players[0].active_power = 2;
    state.observation.revision = ++state.summary.revision;
    await request.post("/__test/advance");
    // The local Super Power activation upgrades to the CO cut-in artwork
    // instead of the generic banner, while the toast keeps announcing it.
    const cutin = page.locator(".power-cutin");
    await expect(cutin).toBeVisible();
    await expect(cutin).toHaveAttribute("data-super", "true");
    await expect(cutin).toHaveAttribute("data-co", "1");
    await expect(cutin).toContainText("Super Power");
    await expect(cutin).toContainText("Andy · Player 1");
    await expect(cutin.locator(".power-cutin-portrait")).toHaveCSS(
      "image-rendering",
      "pixelated",
    );
    await expect(page.locator(".power-activation-banner")).toHaveCount(0);
    await expect(page.locator(".toast-power")).toContainText(
      /Super Power activated.*Andy · Player 1/,
    );
    await expect(tile).toBeFocused();
    // The cut-in clears with the shared display window like the banner.
    await expect(cutin).toHaveCount(0, { timeout: 9_000 });
    await expect(
      page.locator(".hud-player.player-1 .hud-active-power"),
    ).toContainText("Super Power active");
  },
  { timeout: 30_000 },
);

test(
  "keeps the CO cut-in artwork and copy inside the overlay at narrow 200% scale",
  async ({ page, request }) => {
    const atlasPng = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAABH0lEQVR4nO3PkaKDAAAF0GAQBIMgCIJBMAiCQRAMgiAIgsEgCIJBMAgGQTAYBEEQBMEgCILBIAiCIAiCIBgEQRAE7xPeD9zzB4cgCGK325EkSVHUfr+naZphGJZlOY47HA48zx+PR0EQRFE8nU6SJMmyfD6fFUVRVVXTNF3XDcO4XC7X69U0TcuybNu+3W6O49zvd9d1H4+H53m+7z+fz9frFQRBGIZRFMVxnCRJmqbv9zvLsjzPi6L4fD7f77csy6qq6rpumqZt267r+r4fhmEcx9/vN03TPM/Lsqzrum0bgQACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAgj8F/gDmnuhWk7edLMAAAAASUVORK5CYII=",
      "base64",
    );
    await page.route("**/client-sprites/manifest.json", (route) =>
      route.fulfill({
        json: {
          kind: "aw2-client-sprites",
          version: 1,
          atlas: `atlas-${"c".repeat(64)}.png`,
          width: 64,
          height: 64,
          units: {},
          terrain: {},
          portraits: { 1: { x: 0, y: 0, width: 48, height: 48 } },
        },
      }),
    );
    await page.route("**/client-sprites/atlas-*.png", (route) =>
      route.fulfill({ contentType: "image/png", body: atlasPng }),
    );
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await page.setViewportSize({ width: 390, height: 844 });
    for (let i = 0; i < 10; i++)
      await page.locator("#ui-scale-increase").click();
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await connect(page);
    await page.locator('#board [data-x="0"][data-y="0"]').focus();
    battle.players[0].active_power = 1;
    state.observation.revision = ++state.summary.revision;
    await request.post("/__test/advance");
    const cutin = page.locator(".power-cutin");
    await expect(cutin).toBeVisible();
    // Measure only after the entrance slide finishes; mid-animation the band
    // legitimately starts off-screen to the left.
    await expect
      .poll(() =>
        cutin.evaluate((el) =>
          el
            .getAnimations()
            .some(
              (animation) =>
                animation.animationName === "power-cutin" &&
                animation.playState !== "finished",
            ),
        ),
      )
      .toBe(false);
    // The enlarged portrait shrinks with the band so the CO and power tier
    // stay inside the overlay instead of overflowing the clipped screen.
    const overlay = await page
      .locator(".power-activation-overlay")
      .boundingBox();
    for (const part of [
      ".power-cutin-portrait",
      ".power-cutin-copy",
      ".power-cutin-copy > span:last-child",
    ]) {
      const box = await page.locator(part).boundingBox();
      expect(box.x).toBeGreaterThanOrEqual(overlay.x - 1);
      expect(box.x + box.width).toBeLessThanOrEqual(
        overlay.x + overlay.width + 1,
      );
      expect(box.y).toBeGreaterThanOrEqual(overlay.y - 1);
      expect(box.y + box.height).toBeLessThanOrEqual(
        overlay.y + overlay.height + 1,
      );
    }
    // The activation toast shares the screen with the cut-in; the cut-in
    // anchors above the toast stack so neither covers the other.
    const toast = await page.locator(".toast-power").boundingBox();
    for (const part of [
      ".power-cutin-portrait",
      ".power-cutin-copy",
      ".power-cutin-copy > span:last-child",
    ]) {
      const box = await page.locator(part).boundingBox();
      expect(box.y + box.height).toBeLessThanOrEqual(toast.y);
    }
    await expect(cutin).toContainText("CO Power");
    await expect(cutin).toContainText("Andy · Player 1");
  },
  { timeout: 30_000 },
);

test(
  "keeps the CO cut-in inside the overlay at 320x480 200% scale",
  async ({ page, request }) => {
    const atlasPng = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAABH0lEQVR4nO3PkaKDAAAF0GAQBIMgCIJBMAiCQRAMgiAIgsEgCIJBMAgGQTAYBEEQBMEgCILBIAiCIAiCIBgEQRAE7xPeD9zzB4cgCGK325EkSVHUfr+naZphGJZlOY47HA48zx+PR0EQRFE8nU6SJMmyfD6fFUVRVVXTNF3XDcO4XC7X69U0TcuybNu+3W6O49zvd9d1H4+H53m+7z+fz9frFQRBGIZRFMVxnCRJmqbv9zvLsjzPi6L4fD7f77csy6qq6rpumqZt267r+r4fhmEcx9/vN03TPM/Lsqzrum0bgQACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAgj8F/gDmnuhWk7edLMAAAAASUVORK5CYII=",
      "base64",
    );
    await page.route("**/client-sprites/manifest.json", (route) =>
      route.fulfill({
        json: {
          kind: "aw2-client-sprites",
          version: 1,
          atlas: `atlas-${"c".repeat(64)}.png`,
          width: 64,
          height: 64,
          units: {},
          terrain: {},
          portraits: { 1: { x: 0, y: 0, width: 48, height: 48 } },
        },
      }),
    );
    await page.route("**/client-sprites/atlas-*.png", (route) =>
      route.fulfill({ contentType: "image/png", body: atlasPng }),
    );
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await page.setViewportSize({ width: 320, height: 480 });
    for (let i = 0; i < 10; i++)
      await page.locator("#ui-scale-increase").click();
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await connect(page);
    await page.locator('#board [data-x="0"][data-y="0"]').focus();
    battle.players[0].active_power = 1;
    state.observation.revision = ++state.summary.revision;
    await request.post("/__test/advance");
    const cutin = page.locator(".power-cutin");
    await expect(cutin).toBeVisible();
    // Measure only after the entrance slide finishes; mid-animation the band
    // legitimately starts off-screen to the left.
    await expect
      .poll(() =>
        cutin.evaluate((el) =>
          el
            .getAnimations()
            .some(
              (animation) =>
                animation.animationName === "power-cutin" &&
                animation.playState !== "finished",
            ),
        ),
      )
      .toBe(false);
    // Even at the smallest supported layout the height-aware caps keep the
    // portrait and copy inside the overlay instead of clipping above or
    // below the screen.
    const overlay = await page
      .locator(".power-activation-overlay")
      .boundingBox();
    for (const part of [
      ".power-cutin-portrait",
      ".power-cutin-copy",
      ".power-cutin-copy > span:last-child",
    ]) {
      const box = await page.locator(part).boundingBox();
      expect(box.x).toBeGreaterThanOrEqual(overlay.x - 1);
      expect(box.x + box.width).toBeLessThanOrEqual(
        overlay.x + overlay.width + 1,
      );
      expect(box.y).toBeGreaterThanOrEqual(overlay.y - 1);
      expect(box.y + box.height).toBeLessThanOrEqual(
        overlay.y + overlay.height + 1,
      );
    }
    await expect(cutin).toContainText("CO Power");
    await expect(cutin).toContainText("Andy · Player 1");
  },
  { timeout: 30_000 },
);

test(
  "keeps the Super Power cut-in inside the viewport at 1280x720 200% scale",
  async ({ page, request }) => {
    const atlasPng = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAABH0lEQVR4nO3PkaKDAAAF0GAQBIMgCIJBMAiCQRAMgiAIgsEgCIJBMAgGQTAYBEEQBMEgCILBIAiCIAiCIBgEQRAE7xPeD9zzB4cgCGK325EkSVHUfr+naZphGJZlOY47HA48zx+PR0EQRFE8nU6SJMmyfD6fFUVRVVXTNF3XDcO4XC7X69U0TcuybNu+3W6O49zvd9d1H4+H53m+7z+fz9frFQRBGIZRFMVxnCRJmqbv9zvLsjzPi6L4fD7f77csy6qq6rpumqZt267r+r4fhmEcx9/vN03TPM/Lsqzrum0bgQACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAggggAACCCCAAAIIIIAAAgj8F/gDmnuhWk7edLMAAAAASUVORK5CYII=",
      "base64",
    );
    await page.route("**/client-sprites/manifest.json", (route) =>
      route.fulfill({
        json: {
          kind: "aw2-client-sprites",
          version: 1,
          atlas: `atlas-${"c".repeat(64)}.png`,
          width: 64,
          height: 64,
          units: {},
          terrain: {},
          portraits: { 1: { x: 0, y: 0, width: 48, height: 48 } },
        },
      }),
    );
    await page.route("**/client-sprites/atlas-*.png", (route) =>
      route.fulfill({ contentType: "image/png", body: atlasPng }),
    );
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await page.setViewportSize({ width: 1280, height: 720 });
    for (let i = 0; i < 10; i++)
      await page.locator("#ui-scale-increase").click();
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await connect(page);
    await page.locator('#board [data-x="0"][data-y="0"]').focus();
    battle.players[0].active_power = 2;
    state.observation.revision = ++state.summary.revision;
    await request.post("/__test/advance");
    const cutin = page.locator(".power-cutin");
    await expect(cutin).toBeVisible();
    await expect
      .poll(() =>
        cutin.evaluate((el) =>
          el
            .getAnimations()
            .some(
              (animation) =>
                animation.animationName === "power-cutin" &&
                animation.playState !== "finished",
            ),
        ),
      )
      .toBe(false);
    // The portrait and the taller Super Power copy must stay inside the
    // clipped overlay vertically as well as horizontally at enlarged scale.
    const overlay = await page
      .locator(".power-activation-overlay")
      .boundingBox();
    for (const part of [
      ".power-cutin-portrait",
      ".power-cutin-copy",
      ".power-cutin-copy > span:last-child",
    ]) {
      const box = await page.locator(part).boundingBox();
      expect(box.x).toBeGreaterThanOrEqual(overlay.x - 1);
      expect(box.x + box.width).toBeLessThanOrEqual(
        overlay.x + overlay.width + 1,
      );
      expect(box.y).toBeGreaterThanOrEqual(overlay.y - 1);
      expect(box.y + box.height).toBeLessThanOrEqual(
        overlay.y + overlay.height + 1,
      );
    }
    await expect(cutin).toContainText("Super Power");
  },
  { timeout: 30_000 },
);

for (const health of [100, 51, 1])
  test(`shows only the health number in the tile badge at health ${health}`, async ({
    page,
  }) => {
    const state = structuredClone(fixture);
    state.observation.game_state.battle.value.units[0].internal_health = health;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page);
    const unit = page.locator('#board [data-x="0"][data-y="0"]');
    const badge = unit.locator(".unit-health");
    await expect(badge).toHaveText(`${Math.ceil(health / 10)}`);
    await expect(badge).toHaveCSS("background-color", "rgb(23, 23, 23)");
    await expect(unit).toHaveAccessibleName(new RegExp(`health ${health}`));
    await page.setViewportSize({ width: 390, height: 844 });
    const badgeBox = await badge.boundingBox();
    const tileBox = await unit.boundingBox();
    expect(badgeBox.width).toBeLessThan(tileBox.width);
    expect(badgeBox.height).toBeLessThan(tileBox.height);
  });

for (const moved of [false, true])
  test(`opens an enemy Attack menu without submitting until chosen, moved=${moved}`, async ({
    page,
    request,
  }) => {
    const state = structuredClone(fixture);
    if (!moved) state.observation.game_state.battle.value.units[1].y = 0;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page);
    const requests = [];
    page.on("request", (req) => {
      if (req.url().endsWith("/commands") && req.method() === "POST")
        requests.push(req.postDataJSON());
    });
    const source = page.locator('#board [data-x="0"][data-y="0"]');
    await source.click();
    if (moved) await page.locator('#board [data-x="1"][data-y="0"]').click();
    const enemy = page.locator(
      `#board [data-x="1"][data-y="${moved ? 1 : 0}"]`,
    );
    await enemy.focus();
    await page.keyboard.press("Enter");
    const menu = page.getByRole("dialog", {
      name: "Attack enemy",
      exact: true,
    });
    await expect(menu).toBeVisible();
    await expect(
      menu.getByRole("button", { name: "Attack", exact: true }),
    ).toBeFocused();
    expect((await (await request.get("/__test/stats")).json()).commands).toBe(
      0,
    );
    await page.keyboard.press("Escape");
    await expect(menu).toHaveCount(0);
    await expect(source).toHaveAttribute("data-acting-unit", "true");
    await enemy.click();
    await menu.getByRole("button", { name: "Attack", exact: true }).click();
    await expect(page.locator(".command-result")).toContainText("completed");
    expect(requests).toHaveLength(1);
    // This server advertises move_attack for both movement and in-place attacks.
    expect(requests[0].action.kind).toBe("move_attack");
    expect(requests[0].action.path).toEqual(
      moved ? [{ contract_version: 1, x: 1, y: 0 }] : [],
    );
  });

test("does not offer an enemy Attack menu for incompatible targets or blocked movement", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[1].unit_type = 16;
  state.observation.game_state.battle.value.units[1].y = 0;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await expect(
    page.getByRole("dialog", { name: "Attack enemy", exact: true }),
  ).toHaveCount(0);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("discards an enemy Attack menu when the committed boundary changes", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[1].y = 0;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await expect(
    page.getByRole("dialog", { name: "Attack enemy", exact: true }),
  ).toBeVisible();
  state.summary.revision = state.observation.revision = 2;
  await page.locator("#refresh").click();
  await expect(
    page.getByRole("dialog", { name: "Attack enemy", exact: true }),
  ).toHaveCount(0);
  await expect(page.locator("#board [data-acting-unit]")).toHaveCount(0);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

for (const indirect of [false, true])
  test(`automatically marks eligible enemies and updates after routing, indirect=${indirect}`, async ({
    page,
  }) => {
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    if (indirect) {
      battle.units[0].unit_type = 10;
      battle.units[0].ammo = 9;
    } else battle.units[1].y = 0;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page);
    const source = page.locator('#board [data-x="0"][data-y="0"]');
    const enemy = page.locator(
      `#board [data-x="1"][data-y="${indirect ? 1 : 0}"]`,
    );
    await source.click();
    await expect(enemy).toHaveAttribute("data-attackable-enemy", "true");
    await expect(enemy).toHaveAccessibleName(/Attackable enemy/);
    await expect(enemy.locator(".enemy-target-label")).toHaveText("ATTACK");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator("#zoom").fill("36");
    const tileBox = await enemy.boundingBox();
    const labelBox = await enemy.locator(".enemy-target-label").boundingBox();
    expect(labelBox.x).toBeGreaterThanOrEqual(tileBox.x);
    expect(labelBox.x + labelBox.width).toBeLessThanOrEqual(
      tileBox.x + tileBox.width,
    );
    await expect(source).not.toHaveAttribute("data-attackable-enemy");
    await expect(page.locator("#attack-range")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await page.locator('#board [data-x="0"][data-y="1"]').click();
    await expect(page.locator("#board [data-attackable-enemy]")).toHaveCount(0);
    await source.click();
    await expect(enemy).toHaveAttribute("data-attackable-enemy", "true");
    await page.keyboard.press("Escape");
    await page.keyboard.press("Escape");
    await expect(page.locator("#board [data-attackable-enemy]")).toHaveCount(0);
  });

test("does not highlight an enemy when the selected artillery has no ammunition", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.units[0].unit_type = 10;
  battle.units[0].ammo = 0;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await expect(page.locator("#board [data-attackable-enemy]")).toHaveCount(0);
});

test("keeps the used check and number below the enemy target label at minimum tile size", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[1].used_this_turn = true;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator("#zoom").fill("36");
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  const enemy = page.locator('#board [data-x="1"][data-y="1"]');
  const label = await enemy.locator(".enemy-target-label").boundingBox();
  const used = await enemy.locator(".used-mark").boundingBox();
  const hp = await enemy.locator(".unit-health").boundingBox();
  const tile = await enemy.boundingBox();
  expect(used.y).toBeGreaterThanOrEqual(label.y + label.height);
  expect(hp.x).toBeGreaterThanOrEqual(tile.x);
  expect(hp.x + hp.width).toBeLessThanOrEqual(tile.x + tile.width);
});

test("uses Wait after cancelling movement and preserves the label in action history", async ({
  page,
}) => {
  await connect(page);
  const origin = page.locator('#board [data-x="0"][data-y="0"]');
  await origin.click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  const menu = page.getByRole("dialog", { name: "Unit actions" });
  await expect(
    menu.getByRole("button", { name: "Move & Wait", exact: true }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await origin.click();
  await expect(
    menu.getByRole("button", { name: "Wait", exact: true }),
  ).toBeVisible();
  const sent = page.waitForRequest(
    (req) => req.url().endsWith("/commands") && req.method() === "POST",
  );
  await menu.getByRole("button", { name: "Wait", exact: true }).click();
  expect((await sent).postDataJSON().action.path).toEqual([]);
  await expect(page.locator(".command-result .activity-action")).toHaveText(
    "Wait",
  );
  await page.getByRole("button", { name: "End turn", exact: true }).click();
  await page.locator("#submit-action").click();
  await expect(page.locator(".command-result")).toContainText("completed");
  await page.locator(".command-history summary").click();
  await expect(page.locator(".command-history .activity-action")).toHaveText(
    "Wait",
  );
});

test("uses the full page width and recovers map space for larger fitted tiles", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1920, height: 1200 });
  const state = structuredClone(fixture);
  const map = state.observation.game_state.battle.value.map;
  map.width = 20;
  map.height = 8;
  map.tiles = Array.from({ length: 160 }, (_, i) => ({
    ...map.tiles[0],
    x: i % 20,
    y: Math.floor(i / 20),
  }));
  await upload(page, state);
  await expect(page.locator("#board .tile")).toHaveCount(160);
  const fitted = Number(await page.locator("#zoom").inputValue());
  const main = await page.locator("main").boundingBox();
  const scroll = await page.locator("#map-scroll").boundingBox();
  expect(main.x).toBe(0);
  expect(main.width).toBe(1920);
  const workspace = await page.locator(".workspace").boundingBox();
  expect(Math.abs(workspace.x + workspace.width / 2 - 960)).toBeLessThan(1);
  expect(scroll.width).toBeGreaterThan(1500);
  // Compare with the previous capped/padded layout using the same map and viewport.
  const previousLayout = await page.addStyleTag({
    content: `
    header, main { max-width: 1500px; margin: auto; padding: 20px; }
    .map-panel { padding-inline: 18px; }
    .workspace { gap: 16px; }
  `,
  });
  await expect
    .poll(async () => Number(await page.locator("#zoom").inputValue()))
    .toBeLessThan(fitted);
  await previousLayout.evaluate((e) => e.remove());
  await expect(page.locator("#zoom")).toHaveValue(String(fitted));
  const board = await page.locator("#board").boundingBox();
  expect(board.width).toBeLessThanOrEqual(scroll.width);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator("#zoom")).toHaveValue("36");
  const narrowScroll = await page.locator("#map-scroll").boundingBox();
  expect(narrowScroll.x).toBeLessThanOrEqual(10);
  expect(narrowScroll.width).toBeGreaterThanOrEqual(370);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});

for (const scale of [50, 100, 200])
  test(`keeps compact page margins and controls usable at ${scale}% scale`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const adjust = page.locator(
      scale < 100 ? "#ui-scale-decrease" : "#ui-scale-increase",
    );
    for (
      let current = 100;
      current !== scale;
      current += scale < 100 ? -10 : 10
    )
      await adjust.click();
    await connect(page);
    const main = await page.locator("main").boundingBox();
    const map = await page.locator("#map-scroll").boundingBox();
    expect(main.x).toBe(0);
    expect(main.width).toBeLessThanOrEqual(391);
    expect(map.x).toBeLessThanOrEqual(20);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
    await page.locator("#board .tile").first().focus();
    await page.keyboard.press("ArrowRight");
    await expect(page.locator('#board [data-x="1"][data-y="0"]')).toBeFocused();
    await expect(page.locator("#fit-map")).toBeVisible();
  });

test("expands the board to its full height at large manual tile sizes", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const map = state.observation.game_state.battle.value.map;
  map.width = 16;
  map.height = 15;
  map.tiles = Array.from({ length: 240 }, (_, i) => ({
    ...map.tiles[0],
    x: i % 16,
    y: Math.floor(i / 16),
  }));
  await upload(page, state);
  await page.locator("#zoom").fill("90");
  const board = await page.locator("#board").boundingBox();
  expect(board.height).toBe(1364);
  expect(
    await page
      .locator("#map-scroll")
      .evaluate((e) => e.scrollHeight <= e.clientHeight),
  ).toBe(true);
  expect(
    await page
      .locator("#map-scroll")
      .evaluate((e) => e.scrollWidth > e.clientWidth),
  ).toBe(true);
  await page.locator('#board [data-x="0"][data-y="0"]').focus();
  for (let row = 0; row < 14; row++) await page.keyboard.press("ArrowDown");
  const last = page.locator('#board [data-x="0"][data-y="14"]');
  await expect(last).toBeFocused();
  await expect(last).toBeInViewport();
  await page.getByRole("button", { name: "Fit to width", exact: true }).click();
  await expect(page.locator("#fit-map")).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

for (const broken of [false, true])
  test(`uses a local CO portrait when available and initials otherwise, broken=${broken}`, async ({
    page,
  }) => {
    const atlas = `atlas-${"b".repeat(64)}.png`;
    await page.route("**/client-sprites/manifest.json", (route) =>
      route.fulfill({
        json: {
          kind: "aw2-client-sprites",
          version: 1,
          atlas,
          width: 48,
          height: 48,
          units: {},
          terrain: {},
          portraits: { 1: { x: 0, y: 0, width: 48, height: 48 } },
        },
      }),
    );
    await page.route(`**/client-sprites/${atlas}`, (route) =>
      route.fulfill({
        contentType: broken ? "text/plain" : "image/svg+xml",
        body: broken
          ? "invalid image"
          : '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48"><rect width="48" height="48" fill="#508060"/></svg>',
      }),
    );
    await connect(page);
    if (broken) {
      await expect(page.locator(".co-emblem").first()).toHaveText("AN");
      await expect(page.locator("[data-co-portrait]")).toHaveCount(0);
    } else {
      await expect(page.locator('[data-co-portrait="1"]')).toBeVisible();
      const portrait = page.locator('[data-co-portrait="1"]');
      await expect(portrait).toHaveCSS("width", "48px");
      await expect(portrait).toHaveCSS("height", "48px");
      const box = await portrait.boundingBox();
      const frame = await page.locator(".co-emblem").first().boundingBox();
      expect(box.x).toBeGreaterThanOrEqual(frame.x);
      expect(box.x + box.width).toBeLessThanOrEqual(frame.x + frame.width);
      expect(box.y).toBeGreaterThanOrEqual(frame.y);
      expect(box.y + box.height).toBeLessThanOrEqual(frame.y + frame.height);
      await page.setViewportSize({ width: 390, height: 844 });
      await expect(portrait).toBeVisible();
      await expect(page.locator(".co-emblem").first()).toHaveText("");
    }
    await expect(page.locator(".co-emblem").nth(1)).toHaveText("MA");
    await expect(
      page.getByLabel("Commanding officer: Andy", { exact: true }),
    ).toBeVisible();
  });

test("shows damage and luck before confirming an enemy-tile attack", async ({
  page,
  request,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[1].y = 0;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await expect(page.locator("#attack-damage-preview")).toContainText(
    "Estimated damage: 49%",
  );
  await expect(page.locator("#attack-damage-preview")).toContainText("49–57%");
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
  await page
    .getByRole("dialog", { name: "Attack enemy", exact: true })
    .getByRole("button", { name: "Attack", exact: true })
    .click();
  await expect(page.locator(".command-result")).toContainText("completed");
});

test("keeps the damage preview and final Attack usable at narrow 200% scale", async ({
  page,
  request,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  for (let i = 0; i < 10; i++) await page.locator("#ui-scale-increase").click();
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="1"]').click();
  await expect(page.locator("#attack-damage-preview")).toContainText(
    "Estimated damage: 38%",
  );
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
  const attack = page
    .getByRole("dialog", { name: "Attack enemy", exact: true })
    .getByRole("button", { name: "Attack", exact: true });
  await attack.scrollIntoViewIfNeeded();
  await expect(attack).toBeInViewport();
  await attack.click();
  await expect(page.locator(".command-result")).toContainText("completed");
});

test("Cruiser previews two different copter drops over sea before one command", async ({
  page,
  request,
}) => {
  await page.setViewportSize({ width: 390, height: 640 });
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.units[0].unit_type = 22;
  for (const tile of battle.map.tiles) tile.terrain_class = 7;
  battle.units[0].cargo_references = [3, 4];
  battle.units.push({
    ...battle.units[0],
    reference: 3,
    unit_slot: 3,
    unit_type: 19,
    embarked: true,
    used_this_turn: true,
    cargo_references: [],
  });
  state.observation.unit_identities.push({
    reference: 3,
    identity_id: "4",
    generation: 1,
  });
  battle.units.push({
    ...battle.units.at(-1),
    reference: 4,
    unit_slot: 4,
    unit_type: 20,
  });
  state.observation.unit_identities.push({
    reference: 4,
    identity_id: "5",
    generation: 1,
  });
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await page.route("**/v1/capabilities", async (route) => {
    const response = await route.fetch();
    const capabilities = await response.json();
    capabilities.actions.push({
      contract_version: 1,
      name: "unload",
      implemented: true,
      available: true,
      verification: "synthetic",
      unavailable_reason: null,
    });
    await route.fulfill({ response, json: capabilities });
  });
  await connect(page);
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  const menu = page.getByRole("dialog", { name: "Unit actions" });
  await menu.getByRole("button", { name: "Unload", exact: true }).click();
  await menu
    .getByRole("button", { name: "Passenger 1: Battle Copter", exact: true })
    .click();
  await expect(menu).toBeHidden();
  const drop = page.locator('#board [data-x="1"][data-y="0"]');
  await expect(drop).toHaveAttribute("data-drop-target", "true");
  await expect(drop).toBeFocused();
  await drop.click();
  await expect(drop).toHaveAttribute("data-drop-selected", "D1");
  const passenger = menu.getByRole("button", {
    name: "Passenger 2: Transport Copter",
    exact: true,
  });
  await passenger.click();
  await expect(menu).toBeHidden();
  await page.getByRole("button", { name: "Cancel drop selection" }).click();
  await expect(menu).toBeVisible();
  await expect(drop).toHaveAttribute("data-drop-selected", "D1");
  await passenger.click();
  await expect(menu).toBeHidden();
  const secondDrop = page.locator('#board [data-x="0"][data-y="1"]');
  await expect(secondDrop).toHaveAttribute("data-drop-target", "true");
  await secondDrop.click();
  await expect(secondDrop).toHaveAttribute("data-drop-selected", "D2");
  const submit = menu.getByRole("button", { name: "Unload selected cargo" });
  await expect(submit).toBeFocused();
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
  await page.unroute("**/state");
  const command = page.waitForRequest(
    (req) => req.url().endsWith("/commands") && req.method() === "POST",
  );
  await submit.click();
  expect((await command).postDataJSON().action).toEqual({
    contract_version: 1,
    kind: "unload",
    transport_id: "1",
    path: [],
    drops: [
      {
        contract_version: 1,
        unit_id: "4",
        destination: { contract_version: 1, x: 1, y: 0 },
      },
      {
        contract_version: 1,
        unit_id: "5",
        destination: { contract_version: 1, x: 0, y: 1 },
      },
    ],
  });
  await expect(page.locator(".command-result")).toContainText(
    "Command status: completed",
  );
});

test("inspector and attack preview show the defending tile rating before confirmation", async ({
  page,
  request,
}) => {
  await connect(page);
  await page.locator('#board [data-x="1"][data-y="1"]').click();
  await expect(
    page.locator("#inspector [data-terrain-defense]"),
  ).toHaveAttribute("data-terrain-defense", "3");
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await expect(
    page.locator("#inspector [data-terrain-defense]"),
  ).toHaveAttribute("data-terrain-defense", "1");
  await page.locator('#board [data-x="0"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  await page.locator('#board [data-x="1"][data-y="1"]').click();
  const menu = page.getByRole("dialog", { name: "Attack enemy", exact: true });
  await expect(menu.locator("[data-terrain-defense]")).toHaveAttribute(
    "data-terrain-defense",
    "3",
  );
  await expect(menu).toContainText("Defending tile defense:");
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("held right-click previews friendly and enemy ranges without changing a route or persistent toggle", async ({
  page,
  request,
}) => {
  await connect(page);
  const origin = page.locator('#board [data-x="0"][data-y="0"]');
  const enemy = page.locator('#board [data-x="1"][data-y="1"]');
  await origin.click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  const menu = page.getByRole("dialog", { name: "Unit actions" });
  await expect(menu).toBeVisible();
  await page.locator("#attack-range").click();
  const before = await page
    .locator("#board .attackable")
    .evaluateAll((nodes) => nodes.map((n) => [n.dataset.x, n.dataset.y]));
  for (const unit of [origin, enemy]) {
    await unit.hover();
    await page.mouse.down({ button: "right" });
    await expect(
      page.getByRole("status").filter({ hasText: "Attack range preview:" }),
    ).toBeVisible();
    await expect(menu).toBeVisible();
    await expect(origin).toHaveAttribute("data-acting-unit", "true");
    await expect(
      page.locator('#board [data-x="1"][data-y="0"]'),
    ).toHaveAttribute("data-destination", "true");
    await page.mouse.move(5, 5);
    await page.mouse.up({ button: "right" });
    await expect(
      page.getByRole("status").filter({ hasText: "Attack range preview:" }),
    ).toHaveCount(0);
    expect(
      await page
        .locator("#board .attackable")
        .evaluateAll((nodes) => nodes.map((n) => [n.dataset.x, n.dataset.y])),
    ).toEqual(before);
    await expect(page.locator("#attack-range")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await expect(menu).toBeVisible();
  }
  await page.locator("#attack-range").click();
  await enemy.hover();
  await page.mouse.down({ button: "right" });
  await expect(page.locator("#board .attackable")).not.toHaveCount(0);
  await page.evaluate(() => window.dispatchEvent(new Event("blur")));
  await expect(
    page.getByRole("status").filter({ hasText: "Attack range preview:" }),
  ).toHaveCount(0);
  await page.mouse.up({ button: "right" });
  await expect(page.locator("#board .attackable")).toHaveCount(0);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("held range clears on pointer cancellation, lost capture, and committed state changes", async ({
  page,
  request,
}) => {
  await connect(page);
  const origin = page.locator('#board [data-x="0"][data-y="0"]');
  const status = page
    .getByRole("status")
    .filter({ hasText: "Attack range preview:" });
  for (const event of ["pointercancel", "lostpointercapture"]) {
    await origin.hover();
    await page.mouse.down({ button: "right" });
    await expect(status).toBeVisible();
    await origin.dispatchEvent(event, { pointerId: 1 });
    await expect(status).toHaveCount(0);
    await page.mouse.up({ button: "right" });
    await expect(page.locator("#board .attackable")).toHaveCount(0);
  }
  await origin.hover();
  await page.mouse.down({ button: "right" });
  await expect(status).toBeVisible();
  await request.post("/__test/advance");
  await expect(page.locator("#boundary")).toContainText("Revision 2");
  await expect(status).toHaveCount(0);
  await page.mouse.up({ button: "right" });
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("held preview uses an enemy indirect unit's observed range", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[1].unit_type = 10;
  state.observation.game_state.battle.value.units[1].ammo = 9;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  const enemy = page.locator('#board [data-x="1"][data-y="1"]');
  await enemy.hover();
  await page.mouse.down({ button: "right" });
  await expect(
    page
      .getByRole("status")
      .filter({ hasText: "Attack range preview: Artillery" }),
  ).toBeVisible();
  await expect(page.locator('#board [data-x="0"][data-y="0"]')).toHaveClass(
    /attackable/,
  );
  await expect(page.locator('#board [data-x="1"][data-y="0"]')).not.toHaveClass(
    /attackable/,
  );
  await page.mouse.up({ button: "right" });
  await expect(page.locator("#board .attackable")).toHaveCount(0);
});

test("shows Max's reduced range and Grit's extended range on the map", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const battle = state.observation.game_state.battle.value;
  battle.co_effects_enabled = { status: "available", value: true, reasons: [] };
  battle.players[0].co_id = 2;
  battle.players[1].co_id = 5;
  for (const unit of battle.units) {
    unit.unit_type = 10;
    unit.ammo = 9;
  }
  Object.assign(battle.units[1], { x: 4, y: 0 });
  battle.map.width = 5;
  for (const y of [0, 1])
    for (const x of [2, 3, 4])
      battle.map.tiles.push({ ...battle.map.tiles[1], x, y });
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page, 10);

  const tile = (x) => page.locator(`#board [data-x="${x}"][data-y="0"]`);
  await tile(0).click();
  await page.locator("#attack-range").click();
  await expect(tile(2)).toHaveClass(/attackable/);
  await expect(tile(3)).not.toHaveClass(/attackable/);
  await expect(tile(4)).not.toHaveAttribute("data-attackable-enemy");

  await page.locator("#enemy-threats").check();
  await expect(tile(0)).toHaveClass(/threatened/);
  await expect(tile(3)).not.toHaveClass(/threatened/);
  await tile(4).hover();
  await page.mouse.down({ button: "right" });
  await expect(tile(0)).toHaveClass(/attackable/);
  await expect(tile(3)).not.toHaveClass(/attackable/);
  await page.mouse.up({ button: "right" });
  await expect(tile(0)).not.toHaveClass(/attackable/);
});

test("held middle-click previews either side's movement and restores all prior overlays and drafts", async ({
  page,
  request,
}) => {
  await connect(page);
  const origin = page.locator('#board [data-x="0"][data-y="0"]');
  const enemy = page.locator('#board [data-x="1"][data-y="1"]');
  await origin.click();
  await page.locator('#board [data-x="1"][data-y="0"]').click();
  const menu = page.getByRole("dialog", { name: "Unit actions" });
  await expect(menu).toBeVisible();
  await page.locator("#attack-range").click();
  await page.locator("#enemy-threats").check();
  const overlays = () =>
    page
      .locator("#board .tile")
      .evaluateAll((nodes) =>
        nodes.map((n) => [
          n.dataset.x,
          n.dataset.y,
          n.classList.contains("reachable"),
          n.classList.contains("allied-transit"),
          n.classList.contains("attackable"),
          n.classList.contains("threatened"),
        ]),
      );
  const before = await overlays();
  const status = page
    .getByRole("status")
    .filter({ hasText: "Movement range preview:" });
  for (const unit of [origin, enemy]) {
    await unit.hover();
    await page.mouse.down({ button: "middle" });
    await expect(status).toBeVisible();
    await expect(page.locator("#board .reachable")).not.toHaveCount(0);
    await expect(
      page.locator("#board .attackable, #board .threatened"),
    ).toHaveCount(0);
    await expect(menu).toBeVisible();
    await expect(origin).toHaveAttribute("data-acting-unit", "true");
    await expect(
      page.locator('#board [data-x="1"][data-y="0"]'),
    ).toHaveAttribute("data-destination", "true");
    await page.mouse.move(4, 4);
    await page.mouse.up({ button: "middle" });
    await expect(status).toHaveCount(0);
    expect(await overlays()).toEqual(before);
    await expect(menu).toBeVisible();
    await expect(page.locator("#attack-range")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  }
  expect(
    await origin.evaluate(
      (node) =>
        !node.dispatchEvent(
          new MouseEvent("auxclick", {
            button: 1,
            bubbles: true,
            cancelable: true,
          }),
        ),
    ),
  ).toBe(true);
  expect(
    await origin.evaluate(
      (node) =>
        !node.dispatchEvent(
          new MouseEvent("mousedown", {
            button: 1,
            bubbles: true,
            cancelable: true,
          }),
        ),
    ),
  ).toBe(true);
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

test("middle preview clears on cancel, lost capture, blur, hidden documents and state changes", async ({
  page,
  request,
}) => {
  await connect(page);
  const unit = page.locator('#board [data-x="0"][data-y="0"]');
  const status = page
    .getByRole("status")
    .filter({ hasText: "Movement range preview:" });
  for (const reason of [
    "pointercancel",
    "lostpointercapture",
    "blur",
    "hidden",
  ]) {
    await unit.hover();
    await page.mouse.down({ button: "middle" });
    await expect(status).toBeVisible();
    if (reason === "blur")
      await page.evaluate(() => window.dispatchEvent(new Event("blur")));
    else if (reason === "hidden")
      await page.evaluate(() => {
        Object.defineProperty(document, "hidden", {
          value: true,
          configurable: true,
        });
        document.dispatchEvent(new Event("visibilitychange"));
        delete document.hidden;
      });
    else await unit.dispatchEvent(reason, { pointerId: 1 });
    await expect(status).toHaveCount(0);
    await page.mouse.up({ button: "middle" });
    await expect(page.locator("#board .reachable")).toHaveCount(0);
  }
  await unit.hover();
  await page.mouse.down({ button: "middle" });
  await expect(status).toBeVisible();
  await request.post("/__test/advance");
  await expect(page.locator("#boundary")).toContainText("Revision 2");
  await expect(status).toHaveCount(0);
  await page.mouse.up({ button: "middle" });
  expect((await (await request.get("/__test/stats")).json()).commands).toBe(0);
});

for (const [first, second, label] of [
  ["middle", "right", "Movement"],
  ["right", "middle", "Attack"],
])
  test(`first held range gesture wins: ${first} then ${second}`, async ({
    page,
  }) => {
    await connect(page);
    const unit = page.locator('#board [data-x="0"][data-y="0"]');
    const status = page
      .getByRole("status")
      .filter({ hasText: `${label} range preview:` });
    await unit.hover();
    await page.mouse.down({ button: first });
    await expect(status).toBeVisible();
    await page.mouse.down({ button: second });
    await expect(status).toBeVisible();
    await page.mouse.up({ button: second });
    await expect(status).toBeVisible();
    await page.mouse.down({ button: second });
    await expect(status).toBeVisible();
    await page.mouse.up({ button: first });
    await expect(status).toHaveCount(0);
    await page.mouse.up({ button: second });
    await expect(
      page.getByRole("status").filter({ hasText: "range preview:" }),
    ).toHaveCount(0);
    await expect(
      page.locator("#board .reachable, #board .attackable"),
    ).toHaveCount(0);
  });

for (const [unitType, terrain, other, reachable] of [
  [1, 3, 7, false],
  [19, 3, 7, true],
  [22, 7, 3, false],
  [5, 5, 3, false],
])
  test(`middle movement preview follows terrain rules for unit ${unitType}`, async ({
    page,
  }) => {
    const state = structuredClone(fixture);
    const b = state.observation.game_state.battle.value;
    b.units[1].unit_type = unitType;
    b.units[1].fuel = 3;
    b.map.tiles.find((t) => t.x === 1 && t.y === 0).terrain_class = terrain;
    b.map.tiles.find((t) => t.x === 0 && t.y === 1).terrain_class = other;
    if (unitType === 22)
      b.map.tiles.find((t) => t.x === 1 && t.y === 1).terrain_class = 11;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page);
    const unit = page.locator('#board [data-x="1"][data-y="1"]');
    await unit.hover();
    await page.mouse.down({ button: "middle" });
    await expect(page.locator('#board [data-x="1"][data-y="0"]')).toHaveClass(
      /reachable/,
    );
    if (reachable)
      await expect(page.locator('#board [data-x="0"][data-y="1"]')).toHaveClass(
        /reachable/,
      );
    else
      await expect(
        page.locator('#board [data-x="0"][data-y="1"]'),
      ).not.toHaveClass(/reachable/);
    await page.mouse.up({ button: "middle" });
    await expect(page.locator("#board .reachable")).toHaveCount(0);
  });

test("middle preview reports unavailable movement rather than guessing through fog", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.fog_enabled.value = true;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="1"][data-y="1"]').hover();
  await page.mouse.down({ button: "middle" });
  await expect(
    page.getByRole("status").filter({ hasText: "Movement range preview:" }),
  ).toContainText("Movement range unavailable because fog");
  await expect(page.locator("#board .reachable")).toHaveCount(0);
  await page.mouse.up({ button: "middle" });
});

test("middle movement preview respects exhausted fuel", async ({ page }) => {
  const state = structuredClone(fixture);
  state.observation.game_state.battle.value.units[1].fuel = 0;
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  await page.locator('#board [data-x="1"][data-y="1"]').hover();
  await page.mouse.down({ button: "middle" });
  await expect(
    page.getByRole("status").filter({ hasText: "Movement range preview:" }),
  ).toContainText("No reachable movement destinations");
  await expect(page.locator("#board .reachable")).toHaveCount(0);
  await page.mouse.up({ button: "middle" });
});

for (const missing of [false, true])
  test(`shoals use their observed coastal variants and fall back to symbols when absent, missing=${missing}`, async ({
    page,
    request,
  }) => {
    const state = structuredClone(fixture),
      ids = [16, 46, 47, 50];
    const tiles = state.observation.game_state.battle.value.map.tiles;
    for (let i = 0; i < tiles.length; i++) {
      tiles[i].terrain_class = 13;
      tiles[i].owner_slot = 0;
      tiles[i].graphical_tile_id = ids[i];
    }
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    const atlas = `atlas-${"c".repeat(64)}.png`;
    const variants = Object.fromEntries(
      ids
        .filter((_, i) => !missing || i < 3)
        .map((id) => [
          `13:${id}`,
          { x: ids.indexOf(id) * 16, y: 0, width: 16, height: 32 },
        ]),
    );
    await page.route("**/client-sprites/manifest.json", (route) =>
      route.fulfill({
        json: {
          kind: "aw2-client-sprites",
          version: 1,
          atlas,
          width: 64,
          height: 32,
          units: {},
          terrain: { "13:0": { x: 0, y: 0, width: 16, height: 32 } },
          terrain_variants: variants,
        },
      }),
    );
    await page.route(`**/client-sprites/${atlas}`, (route) =>
      route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="32"><rect y="16" width="16" height="16" fill="#a00"/><rect x="16" y="16" width="16" height="16" fill="#0a0"/><rect x="32" y="16" width="16" height="16" fill="#00a"/><rect x="48" y="16" width="16" height="16" fill="#aa0"/></svg>',
      }),
    );
    await connect(page);
    await expect(page.locator(".sprite-terrain")).toHaveCount(missing ? 3 : 4);
    const cell = await page
      .locator("#board .tile")
      .first()
      .evaluate((n) =>
        parseFloat(getComputedStyle(n).getPropertyValue("--cell")),
      );
    for (let i = 0; i < (missing ? 3 : 4); i++)
      await expect(
        page.locator(
          `#board [data-x="${tiles[i].x}"][data-y="${tiles[i].y}"] .sprite-terrain`,
        ),
      ).toHaveCSS("background-position", `${-i * cell}px 0px`);
    if (missing)
      await expect(
        page.locator('#board [data-x="1"][data-y="1"]'),
      ).not.toHaveClass(/sprite-tile/);
    await page.locator("#board .tile").first().click();
    await page.keyboard.press("ArrowRight");
    await expect(page.locator("#inspector")).toContainText("Shoal");
    expect((await (await request.get("/__test/stats")).json()).commands).toBe(
      0,
    );
  });

for (const scale of [50, 100, 200])
  test(`places compact match status beside the board with a usable fallback at ${scale}% scale`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 960 });
    const adjust = page.locator(
      scale < 100 ? "#ui-scale-decrease" : "#ui-scale-increase",
    );
    for (
      let current = 100;
      current !== scale;
      current += scale < 100 ? -10 : 10
    )
      await adjust.click();
    await connect(page);
    await expect(page.locator(".map-panel")).toHaveCSS(
      "padding-left",
      scale <= 100 ? "10px" : "4px",
    );
    const board = await page.locator(".board-column").boundingBox();
    const status = await page.locator("#match").boundingBox();
    if (scale <= 100) {
      expect(status.x).toBeGreaterThanOrEqual(board.x + board.width);
      expect(Math.abs(status.y - board.y)).toBeLessThan(2);
    } else {
      expect(board.y + board.height).toBeLessThanOrEqual(status.y);
      expect(status.width).toBeGreaterThan(1200);
    }
    const controls = page.getByRole("group", { name: "Match controls" });
    await expect(controls.getByRole("button")).toHaveCount(4);
    await expect(page.locator(".player-hud .hud-player")).toHaveCount(2);
    await expect(page.getByRole("progressbar")).toHaveCount(2);
    for (const button of await controls.getByRole("button").all()) {
      const bounds = await button.boundingBox();
      expect(bounds.x).toBeGreaterThanOrEqual(0);
      expect(bounds.x + bounds.width).toBeLessThanOrEqual(1280);
    }
    // Keyboard activation still opens a viewport-positioned confirmation.
    const end = controls.getByRole("button", { name: "End turn", exact: true });
    await end.focus();
    await page.keyboard.press("Enter");
    await expect(
      page.getByRole("dialog", { name: "Confirm action" }),
    ).toBeInViewport();
    await page.keyboard.press("Escape");
    await expect(end).toBeFocused();
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.locator(".map-panel")).toHaveCSS("padding-left", "4px");
    const narrowBoard = await page.locator(".board-column").boundingBox();
    const sidebar = await page.locator(".gameplay-sidebar").boundingBox();
    expect(narrowBoard.y + narrowBoard.height).toBeLessThanOrEqual(
      sidebar.y + 1,
    );
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
  });

test("keeps the compact sidebar reachable while scrolling a tall board", async ({
  page,
}) => {
  const state = structuredClone(fixture);
  const map = state.observation.game_state.battle.value.map;
  map.width = 16;
  map.height = 30;
  map.tiles = Array.from({ length: 480 }, (_, i) => ({
    ...map.tiles[0],
    x: i % 16,
    y: Math.floor(i / 16),
  }));
  await upload(page, state);
  await page.locator("#zoom").fill("90");
  await page.evaluate(() => window.scrollTo(0, 750));
  await expect(page.locator("#match-title")).toBeInViewport();
  await expect(
    page.getByRole("group", { name: "Match controls" }),
  ).toBeInViewport();
  const sidebar = page.locator(".gameplay-sidebar");
  const bounds = await sidebar.boundingBox();
  expect(bounds.y).toBe(8);
  expect(bounds.height).toBeLessThanOrEqual(944);
  await sidebar.evaluate((e) => {
    e.scrollTop = e.scrollHeight;
  });
  await expect(page.locator("#inspector")).toBeInViewport();
  await sidebar.evaluate((e) => {
    e.scrollTop = 0;
  });
  await expect(
    page.getByRole("group", { name: "Match controls" }),
  ).toBeInViewport();
  expect(
    await page
      .locator("#map-scroll")
      .evaluate((e) => e.scrollHeight <= e.clientHeight),
  ).toBe(true);
});

for (const columns of [2, 15, 20])
  test(`centers ${columns}-column boards with controls close to the tiles across wide windows`, async ({
    page,
  }) => {
    const state = structuredClone(fixture);
    const map = state.observation.game_state.battle.value.map;
    map.width = columns;
    map.height = 8;
    map.tiles = Array.from({ length: columns * 8 }, (_, i) => ({
      ...map.tiles[0],
      x: i % columns,
      y: Math.floor(i / columns),
    }));
    await upload(page, state);
    for (const viewport of [1440, 1920, 3840, 1280, 2560]) {
      await page.setViewportSize({ width: viewport, height: 1100 });
      await expect
        .poll(async () => {
          const board = await page.locator("#board").boundingBox();
          const side = await page.locator(".gameplay-sidebar").boundingBox();
          return Math.abs(side.x - board.x - board.width - 19);
        })
        .toBeLessThan(1);
      const group = await page.locator(".workspace").boundingBox();
      expect(Math.abs(group.x + group.width / 2 - viewport / 2)).toBeLessThan(
        1,
      );
      const available = viewport - 8 - 348 - 22;
      await expect(page.locator("#zoom")).toHaveValue(
        String(Math.min(90, Math.floor((available - columns + 1) / columns))),
      );
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      ).toBe(true);
    }
    await page.locator("#zoom").fill("36");
    const manual = await page.locator("#board").boundingBox();
    const side = await page.locator(".gameplay-sidebar").boundingBox();
    expect(Math.abs(side.x - manual.x - manual.width - 19)).toBeLessThan(1);
    await page.locator("#coordinates").check();
    await expect(page.locator("#zoom")).toHaveValue("44");
    await page.locator("#fit-map").click();
    await expect(page.locator("#zoom")).toHaveValue("90");
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.locator("#zoom")).toHaveValue(
      columns === 2 ? "90" : "44",
    );
    const narrow = await page.locator("#map-scroll").boundingBox();
    expect(narrow.x).toBeLessThanOrEqual(10);
    expect(narrow.width).toBeGreaterThan(370);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
  });

test("keeps turn context clear for spectators, snapshots, and disconnected views", async ({
  page,
}) => {
  await expect(page.locator("#board-turn")).toContainText("Turn unavailable");
  await upload(page, fixture);
  await expect(page.locator("#board-turn")).toContainText("Player 1’s turn");
  await expect(page.locator("#board-turn")).toContainText(
    "Snapshot · read only",
  );
  await expect(page.locator("#board-turn")).not.toHaveAttribute(
    "data-your-turn",
  );
  await page.route("**/identity", (route) =>
    route.fulfill({
      json: {
        contract_version: 1,
        match_id: fixture.summary.match_id,
        role: "operator",
        player_slot: null,
      },
    }),
  );
  await page
    .getByText("Connection, display, and snapshots", { exact: true })
    .click();
  await page.locator("#match-id").fill(fixture.summary.match_id);
  await page.locator("#token").fill(token);
  await page.locator("#connect button").click();
  await expect(page.locator("#connection")).toContainText("Live");
  await expect(page.locator("#board-turn")).toContainText("Player 1’s turn");
  await expect(page.locator("#board-turn")).not.toContainText("Not your turn");
  await expect(page.locator("#board-turn")).not.toContainText("read only");
  await page.locator("#disconnect").click();
  await expect(page.locator("#board-turn")).toContainText("Turn unavailable");
  await expect(page.locator("#board-turn")).not.toHaveAttribute(
    "data-your-turn",
  );
});

for (const theme of ["light", "dark"])
  test(`keeps the turn heading readable in ${theme} appearance at large scale`, async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme: theme });
    await page.setViewportSize({ width: 390, height: 844 });
    for (let i = 0; i < 10; i++)
      await page.locator("#ui-scale-increase").click();
    await connect(page);
    const heading = page.locator("#board-turn");
    await heading.scrollIntoViewIfNeeded();
    await expect(heading).toContainText("Your turn");
    const rect = await heading.boundingBox();
    expect(rect.x).toBeGreaterThanOrEqual(0);
    expect(rect.x + rect.width).toBeLessThanOrEqual(390);
    const results = await new AxeBuilder({ page })
      .include("#board-turn")
      .withTags(["wcag2a", "wcag2aa"])
      .analyze();
    expect(results.violations).toEqual([]);
  });

test("claims a local launch link once and connects without persisting its credential", async ({
  page,
}) => {
  await expect(page.locator('meta[name="aw2-local-launch"]')).toHaveAttribute(
    "content",
    "1",
  );
  let claims = 0;
  await page.route("**/v1/matches/*/identity", async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      headers: { ...response.headers(), "X-AW2-AI-Settings": "1" },
    });
  });
  await page.route("**/local-launch/matches/*/ai-settings", async (route) => {
    expect(route.request().headers().authorization).toBe(`Bearer ${token}`);
    await route.fulfill({
      json: {
        players: [{ slot: "slot_2", model: "provider/rival", thinking: "off" }],
      },
    });
  });
  await page.route("**/local-launch/matches/*/ai-costs", async (route) => {
    expect(route.request().headers().authorization).toBe(`Bearer ${token}`);
    await route.fulfill({
      json: {
        players: [
          {
            slot: "slot_2",
            usd: "0.02",
            reported: true,
            incomplete: true,
          },
        ],
        total: { usd: "0.02", reported: true, incomplete: true },
      },
    });
  });
  await page.route("**/local-launch/claim", async (route) => {
    claims++;
    expect(new URL(page.url()).hash).toBe("");
    expect(route.request().postDataJSON()).toEqual({ ticket: "t".repeat(40) });
    await route.fulfill({
      json: { match_id: fixture.summary.match_id, token },
    });
  });
  await page.goto("/client/#launch=" + "t".repeat(40));
  await expect(page.locator("#connection")).toContainText("Live");
  await expect(page.locator("#board-turn")).toContainText("Your turn");
  const settings = page.getByRole("region", { name: "AI match settings" });
  await expect(settings.getByText("Player 2", { exact: true })).toBeVisible();
  await expect(
    settings.getByText("provider/rival", { exact: true }),
  ).toBeVisible();
  await expect(settings.getByText("off", { exact: true })).toBeVisible();
  await expect(settings.getByText("Match total (estimated USD)")).toBeVisible();
  await expect(settings.getByText("$0.020000 (partial)")).toHaveCount(2);
  await expect(page.locator("#token")).toHaveValue("");
  expect(new URL(page.url()).hash).toBe("");
  expect(
    await page.evaluate(
      (value) => JSON.stringify([localStorage, sessionStorage]).includes(value),
      token,
    ),
  ).toBe(false);
  await page.reload();
  await expect(page.locator("#board-turn")).toContainText("Turn unavailable");
  expect(claims).toBe(1);
});

test("shows committed low fuel with reduced motion and fog protection", async ({
  page,
}) => {
  const state = structuredClone(fixture),
    battle = state.observation.game_state.battle.value;
  battle.units[0].unit_type = 5;
  battle.units[0].fuel = 34;
  battle.units[0].ammo = 4;
  battle.units[1].unit_type = 5;
  battle.units[1].fuel = 1;
  battle.fog_enabled = { status: "available", value: true, reasons: [] };
  await page.route("**/state", (route) => route.fulfill({ json: state }));
  await connect(page);
  const tile = page.locator('#board [data-x="0"][data-y="0"]');
  const badge = tile.locator(".fuel-warning");
  await expect(badge).toHaveText("F34");
  await expect(tile).toHaveAttribute("data-low-fuel", "34/70");
  await expect(tile).toHaveAccessibleName(/low fuel, 34 of 70/);
  await expect(
    page.locator('#board [data-x="1"][data-y="1"] .fuel-warning'),
  ).toHaveCount(0);
  await expect(
    badge.evaluate((element) => getComputedStyle(element).animationName),
  ).resolves.toBe("fuel-warning-flash");
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(
    badge.evaluate((element) => getComputedStyle(element).animationName),
  ).resolves.toBe("none");
  for (const zoom of ["36", "72", "90"]) {
    await page.locator("#zoom").fill(zoom);
    const fuelBox = await badge.boundingBox();
    const ammoBox = await tile.locator(".ammo-warning").boundingBox();
    expect(fuelBox.x + fuelBox.width).toBeLessThanOrEqual(ammoBox.x);
  }
  battle.units[0].fuel = 70;
  state.summary.revision = state.observation.revision = 2;
  await page.locator("#refresh").click();
  await expect(badge).toHaveCount(0);
});

for (const scale of [50, 200])
  test(`keeps fuel and ammo badges separate at ${scale}% on a narrow viewport`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(
      (value) => localStorage.setItem("aw2-client-ui-scale", String(value)),
      scale,
    );
    const state = structuredClone(fixture);
    const battle = state.observation.game_state.battle.value;
    battle.units[0].unit_type = 5;
    battle.units[0].fuel = 34;
    battle.units[0].ammo = 4;
    await page.route("**/state", (route) => route.fulfill({ json: state }));
    await connect(page);
    const tile = page.locator('#board [data-x="0"][data-y="0"]');
    const fuel = await tile.locator(".fuel-warning").boundingBox();
    const ammo = await tile.locator(".ammo-warning").boundingBox();
    expect(fuel.x + fuel.width).toBeLessThanOrEqual(ammo.x + 0.1);
  });
