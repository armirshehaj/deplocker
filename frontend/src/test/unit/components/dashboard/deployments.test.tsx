import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { screen, within } from "@testing-library/react";
import {
  openDashboard,
  organization,
  shop,
  storefront,
  stubAPI,
} from "./helpers";

const application = {
  id: storefront.id,
  name: "Storefront",
  project: { id: shop.id, name: "Shop" },
};

const succeeded = {
  id: "7c1e5b3a-2d4f-4a6b-8c9d-0e1f2a3b4c06",
  application_id: storefront.id,
  status: "success",
  started_at: "2026-12-30T10:00:00Z",
  completed_at: "2026-12-30T10:01:12Z",
  commit_hash: "0123456789abcdef0123456789abcdef01234567",
  commit_subject: "Sell gift cards",
  error_message: null,
  application,
};

const running = {
  ...succeeded,
  id: "7c1e5b3a-2d4f-4a6b-8c9d-0e1f2a3b4c07",
  status: "health_checking",
  started_at: "2026-12-30T12:00:00Z",
  completed_at: null,
  commit_hash: null,
  commit_subject: null,
};

const failed = {
  ...succeeded,
  id: "7c1e5b3a-2d4f-4a6b-8c9d-0e1f2a3b4c08",
  status: "failed",
  started_at: "2026-12-30T11:00:00Z",
  completed_at: "2026-12-30T11:00:45Z",
  error_message: "Branch 'nope' not found in the repository",
};

const cancelled = {
  ...succeeded,
  id: "7c1e5b3a-2d4f-4a6b-8c9d-0e1f2a3b4c09",
  status: "cancelled",
  error_message: "The deployment was cancelled.",
};

const localTime = (time: string) => new Date(time).toLocaleString();

let answerHistory: () => Response;

// Opens the page and returns the text of each cell, row by row, below the head
async function openHistory(deployments: object[]) {
  answerHistory = () => Response.json(deployments);
  openDashboard("/dashboard/deployments");

  const [, ...rows] = within(await screen.findByRole("table")).getAllByRole(
    "row",
  );
  return rows.map((row) =>
    within(row)
      .getAllByRole("cell")
      .map((cell) => cell.textContent),
  );
}

describe("Deployments", () => {
  beforeEach(() => {
    stubAPI({
      [`GET /deployments?org_id=${organization.id}`]: () => answerHistory(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    localStorage.clear();
  });

  it("shows every deployment in the API's order, with dashes for what a running one lacks", async () => {
    const rows = await openHistory([running, succeeded]);

    expect(
      screen.getAllByRole("columnheader").map((head) => head.textContent),
    ).toEqual(["Status", "Application", "Commit", "Triggered", "Duration"]);
    expect(rows).toEqual([
      [
        "health checking",
        "StorefrontShop",
        "—",
        localTime(running.started_at),
        "—",
      ],
      [
        "success",
        "StorefrontShop",
        "0123456Sell gift cards",
        localTime(succeeded.started_at),
        "1m 12s",
      ],
    ]);
  });

  it.each([
    ["success", "secondary", true],
    ["failed", "destructive", false],
    ["cancelled", "outline", false],
    ["building", "secondary", false],
  ])(
    "draws the pill of a deployment that is %s",
    async (status, variant, green) => {
      await openHistory([{ ...succeeded, status }]);

      const pill = screen.getByText(status);
      expect(pill).toHaveAttribute("data-variant", variant);
      expect(pill.classList.contains("bg-green-700")).toBe(green);
    },
  );

  it("shows a commit whose subject is not recorded", async () => {
    const [[, , commit]] = await openHistory([
      { ...succeeded, commit_subject: null },
    ]);

    expect(commit).toBe("0123456");
  });

  it.each([
    ["UTC", "10:00"],
    ["Asia/Kolkata", "3:30"],
  ])(
    "shows when it was triggered in the viewer's time zone, %s",
    async (zone, time) => {
      vi.stubEnv("TZ", zone);
      const [[, , , triggered]] = await openHistory([succeeded]);

      expect(triggered).toContain(time);
    },
  );

  it("leads to the application's page", async () => {
    await openHistory([succeeded]);

    expect(screen.getByRole("link", { name: "Storefront" })).toHaveAttribute(
      "href",
      `/dashboard/projects/${shop.id}/applications/${storefront.id}`,
    );
  });

  it("shows a failure's message as text under its row, line breaks included", async () => {
    const message =
      'Build failed:\n  <img src="x" onerror="alert(1)">\n<a href="https://example.com">details</a>';
    const rows = await openHistory([
      { ...failed, error_message: message },
      succeeded,
    ]);

    expect(rows.map(([firstCell]) => firstCell)).toEqual([
      "failed",
      message,
      "success",
    ]);

    const shown = screen.getByRole("group", {
      name: `Why the deployment of Storefront triggered ${localTime(failed.started_at)} failed`,
    });
    expect(shown.textContent).toBe(message);
    expect(shown.children).toHaveLength(0);
    expect(shown).toHaveClass("whitespace-pre-wrap");
  });

  it("lets the keyboard reach a failure's message, to scroll it", async () => {
    await openHistory([failed]);

    expect(screen.getByText(failed.error_message)).toHaveAttribute(
      "tabindex",
      "0",
    );
  });

  it("does not repeat why a cancelled deployment ended", async () => {
    const rows = await openHistory([cancelled]);

    expect(rows).toHaveLength(1);
    expect(rows[0][0]).toBe("cancelled");
    expect(
      screen.queryByText("The deployment was cancelled."),
    ).not.toBeInTheDocument();
  });

  it("says on the page why the deployments could not be listed", async () => {
    const refusal = "You are not a member of this organization.";
    answerHistory = () => Response.json({ detail: refusal }, { status: 403 });
    openDashboard("/dashboard/deployments");

    const page = within(await screen.findByRole("main"));
    expect(await page.findByText(refusal)).toBeInTheDocument();
    expect(page.queryByRole("table")).not.toBeInTheDocument();
  });
});
