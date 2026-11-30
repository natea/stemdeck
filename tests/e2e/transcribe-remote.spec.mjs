// A transcription server (openspec change add-remote-transcription): the
// Settings section that sets one up, and what the Transcribe dialog says and
// offers once there is one.
//
// Driven in a real browser against the real backend. No server is ever
// contacted: the Test button's endpoint and the transcription run are stubbed,
// and the addresses saved are ones nothing listens on. The backend is shared
// across the suite, so every test leaves the setting unset.

import { test, expect } from "@playwright/test";
import { seedLibrary, openStudio, exportUi, JOB_ID } from "./helpers.mjs";

const TOKEN = "sd-e2e-token-0123456789";
const ADDRESS = "http://100.101.102.103:8766";
const TEST_ROUTE = "**/api/settings/transcription-server/test";
const PRIVACY =
  "With this on, the audio of the stems you transcribe is sent to this address, and nowhere else. Nothing else about the song is sent.";

const unset = (page) =>
  page.request.post("/api/settings", {
    data: { transcribe_remote_url: "", transcribe_remote_token: "", transcribe_remote_enabled: true },
  });
const serverSettings = async (page) => (await page.request.get("/api/settings")).json();

test.beforeEach(async ({ page }) => { await unset(page); });
test.afterEach(async ({ page }) => { await unset(page); });

// -- Settings > General > Transcription server ---------------------------------

const section = (page) => ({
  title: page.locator('[data-i18n="settings.remote.title"]'),
  privacy: page.locator(".remote-server-privacy"),
  url: page.locator(".set-remote-url"),
  token: page.locator(".set-remote-token"),
  enabled: page.locator(".set-remote-enabled"),
  toggle: () => page.locator(".settings-switch:has(.set-remote-enabled)").click(),
  test: page.locator(".set-remote-test"),
  save: page.locator(".set-remote-save"),
  clear: page.locator(".set-remote-clear"),
  warn: page.locator(".remote-server-warn"),
  msg: page.locator(".remote-server-msg"),
});

async function openSettings(page) {
  await seedLibrary(page);
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await page.locator("#settingsBtn").click();
  await expect(section(page).url).toBeVisible();
}

test.describe("transcription server setting", () => {
  test("starts unset, and says where the audio would go before anything is entered", async ({ page }) => {
    await openSettings(page);
    const s = section(page);
    await expect(s.title).toHaveText("Transcription server");
    await expect(s.privacy).toHaveText(PRIVACY);
    await expect(s.url).toHaveValue("");
    await expect(s.token).toHaveValue("");
    await expect(s.msg).toHaveText("No server set up. Stems are transcribed on this computer.");
    await expect(s.warn).toBeHidden();
    // Nothing to switch on, save, test or clear yet.
    await expect(s.enabled).not.toBeChecked();
    await expect(s.enabled).toBeDisabled();
    for (const button of [s.test, s.save, s.clear]) await expect(button).toBeDisabled();
  });

  test("a server is tested, saved, and its token shown only masked", async ({ page }) => {
    let asked = null;
    await page.route(TEST_ROUTE, async (route) => {
      asked = route.request().postDataJSON();
      await route.fulfill({
        json: { ok: true, host: "100.101.102.103:8766", version: "9.9.9", device: "cuda", transcribers: ["crepe", "piano", "mt3"], busy: false },
      });
    });
    await openSettings(page);
    const s = section(page);
    await s.url.fill(ADDRESS);
    await s.token.fill(TOKEN);
    // Typed like a password.
    await expect(s.token).toHaveAttribute("type", "password");

    await s.test.click();
    await expect(s.msg).toHaveText("Connected: StemDeck 9.9.9, computing on cuda. Transcribers: crepe, piano, mt3.");
    await expect(s.msg).not.toHaveClass(/error/);
    expect(asked).toEqual({ url: ADDRESS, token: TOKEN });
    // Testing saves nothing.
    expect((await serverSettings(page)).transcribe_remote_url).toBeNull();
    await expect(s.url).toHaveValue(ADDRESS);
    await expect(s.token).toHaveValue(TOKEN);

    await s.save.click();
    await expect(s.msg).toHaveText(`Saved, with the access token sd-****${TOKEN.slice(-4)}.`);
    // The token is gone from the field and is never handed back.
    await expect(s.token).toHaveValue("");
    await expect(s.url).toHaveValue(ADDRESS);
    await expect(s.enabled).toBeEnabled();
    await expect(s.enabled).toBeChecked();
    await expect(s.clear).toBeEnabled();
    const saved = await serverSettings(page);
    expect(saved.transcribe_remote_url).toBe(ADDRESS);
    expect(saved.transcribe_remote_enabled).toBe(true);
    expect(saved.transcribe_remote_token_set).toBe(true);
    expect(saved.transcribe_remote_token_masked).toBe(`sd-****${TOKEN.slice(-4)}`);
    expect(JSON.stringify(saved)).not.toContain(TOKEN);
    await expect(page.locator(".settings-pane[data-pane='general']")).not.toContainText(TOKEN);

    // Reopened, the address is there and the token field is empty again.
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.locator("#settingsBtn").click();
    await expect(s.url).toHaveValue(ADDRESS);
    await expect(s.token).toHaveValue("");
    await expect(s.msg).toHaveText(`Saved, with the access token sd-****${TOKEN.slice(-4)}.`);

    // A saved server is tested with its saved token: none is typed, none is sent.
    asked = null;
    await s.test.click();
    await expect.poll(() => asked).toEqual({ url: ADDRESS });
  });

  test("saving a new address keeps the saved token", async ({ page }) => {
    await page.request.post("/api/settings", { data: { transcribe_remote_url: ADDRESS, transcribe_remote_token: TOKEN } });
    await openSettings(page);
    const s = section(page);
    await s.url.fill("spark:8766");
    await s.save.click();
    // Tidied by the server, and the empty token field did not clear the token.
    await expect(s.url).toHaveValue("http://spark:8766");
    await expect(s.msg).toHaveText(`Saved, with the access token sd-****${TOKEN.slice(-4)}.`);
    expect((await serverSettings(page)).transcribe_remote_token_set).toBe(true);
  });

  test("the switch turns sending off without forgetting the address, and Clear forgets both", async ({ page }) => {
    await page.request.post("/api/settings", { data: { transcribe_remote_url: ADDRESS, transcribe_remote_token: TOKEN } });
    await openSettings(page);
    const s = section(page);
    await expect(s.enabled).toBeChecked();

    await s.toggle();
    await expect(s.enabled).not.toBeChecked();
    await expect.poll(async () => (await serverSettings(page)).transcribe_remote_enabled).toBe(false);
    await expect(s.url).toHaveValue(ADDRESS);
    expect((await serverSettings(page)).transcribe_remote_url).toBe(ADDRESS);
    expect((await (await page.request.get("/api/config")).json()).transcription_runs_on).toBe("local");

    await s.toggle();
    await expect(s.enabled).toBeChecked();
    await expect.poll(async () => (await (await page.request.get("/api/config")).json()).transcription_runs_on).toBe("remote");

    await s.clear.click();
    await expect(s.msg).toHaveText("No server set up. Stems are transcribed on this computer.");
    await expect(s.url).toHaveValue("");
    await expect(s.enabled).not.toBeChecked();
    await expect(s.enabled).toBeDisabled();
    const after = await serverSettings(page);
    expect(after.transcribe_remote_url).toBeNull();
    expect(after.transcribe_remote_token_set).toBe(false);
  });

  test("plain http to a computer outside your network is warned about as it is typed", async ({ page }) => {
    await openSettings(page);
    const s = section(page);
    await s.url.fill("http://gpu.example.com:8766");
    await expect(s.warn).toBeVisible();
    await expect(s.warn).toContainText("the access token and the audio would cross the network unencrypted");
    // Not for https, this machine, a private range, a tailnet address or a .ts.net name.
    for (const fine of ["https://gpu.example.com", "http://127.0.0.1:8766", "http://192.168.1.20:8766", ADDRESS, "http://spark.tail1234.ts.net:8766"]) {
      await s.url.fill(fine);
      await expect(s.warn).toBeHidden();
    }
    await s.url.fill("http://8.8.8.8:8766");
    await expect(s.warn).toBeVisible();
  });

  test("an address or a token that is not one is refused in words, and nothing is saved", async ({ page }) => {
    await openSettings(page);
    const s = section(page);
    await s.url.fill("ftp://spark:8766");
    await s.save.click();
    await expect(s.msg).toHaveText("That is not a server address. It looks like http://host:8766.");
    await expect(s.msg).toHaveClass(/error/);
    // What was typed stays in the field to be corrected.
    await expect(s.url).toHaveValue("ftp://spark:8766");

    await s.url.fill(ADDRESS);
    await s.token.fill("short");
    await s.save.click();
    await expect(s.msg).toHaveText("That is not an access token. A token is 16 to 128 characters with no spaces.");
    expect((await serverSettings(page)).transcribe_remote_token_set).toBe(false);
  });

  for (const [reason, sentence] of [
    ["remote_unreachable", "The transcription server could not be reached. Check that it is running and that its address in Settings is right."],
    ["remote_unauthorized", "The transcription server refused the access token. Check the token in Settings."],
    ["remote_incompatible", "StemDeck and the transcription server need to be the same version. Update the older one, then try again."],
  ]) {
    test(`Test says why it could not connect: ${reason}`, async ({ page }) => {
      await page.route(TEST_ROUTE, (route) => route.fulfill({ json: { ok: false, reason, message: "English from the server" } }));
      await openSettings(page);
      const s = section(page);
      await s.url.fill(ADDRESS);
      await s.token.fill(TOKEN);
      await s.test.click();
      await expect(s.msg).toHaveText(sentence);
      await expect(s.msg).toHaveClass(/error/);
      // The fields are left as typed, to correct and try again.
      await expect(s.url).toHaveValue(ADDRESS);
      await expect(s.test).toBeEnabled();
    });
  }

  test("Test says when the server is busy, and shows what a server calls itself as text", async ({ page }) => {
    await page.route(TEST_ROUTE, (route) =>
      route.fulfill({ json: { ok: true, host: "x", version: "<b>9</b>", device: "cuda", transcribers: ["mt3"], busy: true } }),
    );
    await openSettings(page);
    const s = section(page);
    await s.url.fill(ADDRESS);
    await s.test.click();
    await expect(s.msg).toHaveText(
      "Connected: StemDeck <b>9</b>, computing on cuda. Transcribers: mt3. It is busy with another transcription right now.",
    );
    await expect(s.msg.locator("b")).toHaveCount(0);
  });

  test("the section is translated", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("stemdeck.language", JSON.stringify("de")));
    await openSettings(page);
    const s = section(page);
    await expect(s.title).toHaveText("Transkriptionsserver");
    await expect(s.privacy).toContainText("an diese Adresse gesendet und nirgendwohin sonst");
    await expect(s.msg).toHaveText("Kein Server eingerichtet. Stems werden auf diesem Computer transkribiert.");
    await s.url.fill("http://gpu.example.com:8766");
    await expect(s.warn).toContainText("unverschlüsselt");
  });

  test("the setting is found by searching Settings", async ({ page }) => {
    await openSettings(page);
    await page.locator(".settings-search-input").fill("transcription server");
    await expect(page.locator(".settings-results")).toContainText("Transcription server");
  });
});

// -- the Transcribe dialog -------------------------------------------------------

const RUN = new RegExp(`/api/jobs/${JOB_ID}/transcription$`);
const HOST = "spark.tail1234.ts.net:8766";
const made = (notes, ran_on, transcriber = "crepe") => ({ status: "done", notes, code: null, transcriber, ran_on });

const dialog = (page) => ({
  row: page.locator("#t-export-transcribe"),
  box: page.locator("#transcribeDialog"),
  where: page.locator("#transcribeWhere"),
  stem: (name) => page.locator(`#transcribeStems .transcribe-stem[data-stem="${name}"]`),
  status: (name) => page.locator(`#transcribeStems .transcribe-stem[data-stem="${name}"] .transcribe-stem-status`),
  place: (name) => page.locator(`#transcribeStems .transcribe-stem[data-stem="${name}"] .transcribe-stem-place`),
  start: page.locator("#transcribeStart"),
  error: page.locator("#transcribeError"),
  runLocal: page.locator("#transcribeRunLocal"),
});

// What /api/config says about where a run goes, over the real answer.
async function stubConfig(page, fields) {
  await page.route(/\/api\/config$/, async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), ...fields } });
  });
}
const withServer = { transcription_available: true, transcription_local_available: true, transcription_runs_on: "remote", transcription_remote_host: HOST };
const serverOnly = { ...withServer, transcription_local_available: false };

// Stand in for the run. `answers` are what each POST in turn gets.
async function stubRuns(page, answers) {
  const posts = [];
  await page.route(RUN, async (route) => {
    const request = route.request();
    if (request.method() !== "POST") return route.fulfill({ status: 404, json: { detail: "nothing transcribed" } });
    posts.push(request.postDataJSON());
    const answer = answers[Math.min(posts.length, answers.length) - 1];
    await route.fulfill({ status: answer.status ?? 200, json: answer.body });
  });
  return posts;
}

const state = (fields) => ({
  job_id: JOB_ID,
  status: "done",
  stems: ["vocals", "drums", "bass", "other"].map((name) => ({ name })),
  transcription: "done",
  transcription_reason: null,
  transcription_stems: {},
  ...fields,
});
const failed = (reason, stems = {}) => ({
  status: 500,
  body: state({ transcription: "error", transcription_reason: reason, transcription_stems: stems, detail: "transcription failed" }),
});

async function openDialog(page) {
  await exportUi(page).open();
  await dialog(page).row.click();
  await expect(dialog(page).box).toBeVisible();
}

const REMOTE_REASONS = {
  remote_unreachable: "The transcription server could not be reached. Check that it is running and that its address in Settings is right.",
  remote_unauthorized: "The transcription server refused the access token. Check the token in Settings.",
  remote_busy: "The transcription server is busy with another transcription. Try again when it has finished.",
  remote_incompatible: "StemDeck and the transcription server need to be the same version. Update the older one, then try again.",
  remote_lost: "The connection to the transcription server was lost. Stems that had finished kept their notes.",
};

test.describe("Transcribe dialog with a transcription server", () => {
  test("with no server it says the run happens on this computer", async ({ page }) => {
    await openStudio(page);
    await openDialog(page);
    const d = dialog(page);
    await expect(d.where).toHaveText("Transcribing on this computer.");
    await expect(d.where).toHaveAttribute("data-place", "local");
    await expect(d.runLocal).toBeHidden();
  });

  test("with a server it names the address the stems are sent to, before anything is sent", async ({ page }) => {
    await stubConfig(page, withServer);
    const posts = await stubRuns(page, [{ body: state({ transcription_stems: { bass: made(17, "remote") } }) }]);
    await openStudio(page);
    await openDialog(page);
    const d = dialog(page);
    await expect(d.where).toHaveText(`Transcribing on ${HOST}. The audio of the stems you choose is sent to that address.`);
    await expect(d.where).toHaveAttribute("data-place", "remote");
    expect(posts).toEqual([]);
  });

  test("a real setting reaches the dialog: the saved server's host, and no path or token", async ({ page }) => {
    await page.request.post("/api/settings", {
      data: { transcribe_remote_url: `${ADDRESS}/some/path`, transcribe_remote_token: TOKEN },
    });
    await openStudio(page);
    await openDialog(page);
    const d = dialog(page);
    await expect(d.where).toContainText("Transcribing on 100.101.102.103:8766.");
    await expect(d.box).not.toContainText("some/path");
    await expect(d.box).not.toContainText(TOKEN);
  });

  test("each stem says whether it was transcribed here or on the server", async ({ page }) => {
    await stubConfig(page, withServer);
    const posts = await stubRuns(page, [
      { body: state({ transcription_stems: {
        vocals: made(42, "remote"),
        bass: made(17, "local"),
        drums: { status: "skipped", notes: 0, code: null, transcriber: "mt3", ran_on: "remote" },
        other: { status: "error", notes: 0, code: "out_of_memory", transcriber: "mt3", ran_on: "remote" },
      } }) },
    ]);
    await openStudio(page);
    await openDialog(page);
    const d = dialog(page);
    await d.start.click();
    await expect(d.status("vocals")).toHaveText("42 notes");
    // The setting decides: the request names no place.
    expect(posts).toEqual([{ stems: ["vocals", "drums", "bass", "other"] }]);
    await expect(d.place("vocals")).toHaveText("on the server");
    await expect(d.place("vocals")).toHaveAttribute("data-ran-on", "remote");
    await expect(d.place("bass")).toHaveText("on this computer");
    await expect(d.place("drums")).toHaveText("on the server");
    // A stem that failed was transcribed nowhere, and says why instead.
    await expect(d.place("other")).toHaveCount(0);
    await expect(d.status("other")).toHaveText("The computer ran out of memory during the transcription. Close other apps, then try again.");
  });

  test("with no server and everything made here, the rows say nothing about place", async ({ page }) => {
    await stubRuns(page, [{ body: state({ transcription_stems: { bass: made(17, "local"), vocals: { status: "done", notes: 3, code: null, transcriber: "crepe" } } }) }]);
    await openStudio(page);
    await openDialog(page);
    const d = dialog(page);
    await d.start.click();
    await expect(d.status("bass")).toHaveText("17 notes");
    await expect(page.locator(".transcribe-stem-place")).toHaveCount(0);
  });

  for (const [reason, sentence] of Object.entries(REMOTE_REASONS)) {
    test(`${reason}: the run says so and offers to run on this computer`, async ({ page }) => {
      await stubConfig(page, withServer);
      const kept = reason === "remote_lost" ? { bass: made(17, "remote") } : {};
      const posts = await stubRuns(page, [
        failed(reason, kept),
        { body: state({ transcription_stems: { bass: made(17, "local"), vocals: made(9, "local") } }) },
      ]);
      await openStudio(page);
      await openDialog(page);
      const d = dialog(page);
      await d.start.click();

      await expect(d.error).toBeVisible();
      await expect(d.error).toHaveText(sentence);
      // Offered, not done: nothing ran here by itself.
      expect(posts).toHaveLength(1);
      expect(posts[0]).toEqual({ stems: ["vocals", "drums", "bass", "other"] });
      await expect(d.runLocal).toBeVisible();
      await expect(d.runLocal).toHaveText("Run on this computer instead");
      if (reason === "remote_lost") await expect(d.status("bass")).toHaveText("17 notes");

      await d.runLocal.click();
      // Asked for by name, as a new run.
      await expect.poll(() => posts.length).toBe(2);
      expect(posts[1]).toEqual({ stems: ["vocals", "drums", "bass", "other"], where: "local" });
      await expect(d.status("vocals")).toHaveText("9 notes");
      await expect(d.error).toBeHidden();
      await expect(d.runLocal).toBeHidden();
      await expect(d.place("vocals")).toHaveText("on this computer");
    });
  }

  test("where this computer cannot transcribe, a failed link says why and offers nothing", async ({ page }) => {
    await stubConfig(page, serverOnly);
    const posts = await stubRuns(page, [failed("remote_unreachable")]);
    await openStudio(page);
    // The control is offered at all only because there is a server.
    await openDialog(page);
    const d = dialog(page);
    await expect(d.where).toContainText(`Transcribing on ${HOST}.`);
    await d.start.click();
    await expect(d.error).toHaveText(REMOTE_REASONS.remote_unreachable);
    await expect(d.runLocal).toBeHidden();
    expect(posts).toHaveLength(1);
  });

  test("a failure that is not the link's offers no other place to run", async ({ page }) => {
    await stubConfig(page, withServer);
    await stubRuns(page, [failed("cancelled")]);
    await openStudio(page);
    await openDialog(page);
    const d = dialog(page);
    await d.start.click();
    await expect(d.error).toHaveText("The transcription was cancelled.");
    await expect(d.runLocal).toBeHidden();
  });

  test("the dialog is translated", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("stemdeck.language", JSON.stringify("fr")));
    await stubConfig(page, withServer);
    await stubRuns(page, [failed("remote_busy")]);
    await openStudio(page);
    await openDialog(page);
    const d = dialog(page);
    await expect(d.where).toHaveText(`Transcription sur ${HOST}. L'audio des pistes choisies est envoyé à cette adresse.`);
    await d.start.click();
    await expect(d.error).toHaveText("Le serveur de transcription est occupé par une autre transcription. Réessayez quand il aura terminé.");
    await expect(d.runLocal).toHaveText("Lancer plutôt sur cet ordinateur");
  });
});
