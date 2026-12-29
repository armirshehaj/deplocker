import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  mockFetch,
  openDashboard,
  organization,
  shop,
  storefront,
  stubAPI,
} from "./helpers";

const storefrontDetails = {
  ...storefront,
  env_vars: { API_KEY: "k-93f1c07ab2", REGION: "eu-west" },
  routed_domain: "shop.example.com",
  url: "http://shop.example.com:8082",
  last_deployed_at: "2026-03-01T03:15:00Z",
};

const checkoutDetails = {
  ...storefrontDetails,
  id: "1f4d8a90-7c3b-4e21-9f6a-5b6c7d8e9f05",
  name: "Checkout",
  env_vars: { API_KEY: "k-5d20e8461f" },
};

const shopPage = `/dashboard/projects/${shop.id}`;
const storefrontPage = `${shopPage}/applications/${storefront.id}`;
const missingId = "00000000-0000-4000-8000-000000000000";
const notFound = `Application '${missingId}' was not found!`;

let application: object;

// What the page shows beside a label
async function detail(label: string) {
  const term = await screen.findByText(label, { selector: "dt" });
  return term.nextElementSibling as HTMLElement;
}

describe("An application's details", () => {
  beforeEach(() => {
    application = storefrontDetails;
    stubAPI({
      [`GET /projects?org_id=${organization.id}`]: () => Response.json([shop]),
      [`GET /projects/${shop.id}`]: () => Response.json(shop),
      [`GET /applications?project_id=${shop.id}`]: () =>
        Response.json([storefront]),
      [`GET /applications/${storefront.id}`]: () => Response.json(application),
      [`GET /applications/${checkoutDetails.id}`]: () =>
        Response.json(checkoutDetails),
      [`GET /applications/${missingId}`]: () =>
        Response.json({ detail: notFound }, { status: 404 }),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    localStorage.clear();
  });

  it("open from the project's applications and lead back to them", async () => {
    openDashboard(shopPage);
    fireEvent.click(await screen.findByRole("link", { name: "Storefront" }));

    expect(
      await screen.findByRole("heading", { name: "Storefront" }),
    ).toBeInTheDocument();
    expect(screen.getByText("The pages customers see")).toBeInTheDocument();
    expect(await detail("Status")).toHaveTextContent("running");
    expect(await detail("Branch")).toHaveTextContent("main");

    fireEvent.click(screen.getByRole("link", { name: "Back to applications" }));

    expect(
      await screen.findByRole("heading", { name: "Shop" }),
    ).toBeInTheDocument();
  });

  it("link the domain to the address it answers on, in a new tab", async () => {
    openDashboard(storefrontPage);
    const domain = await detail("Domain");

    const link = within(domain).getByRole("link", { name: "shop.example.com" });
    expect(link).toHaveAttribute("href", "http://shop.example.com:8082");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noreferrer");
    expect(domain).not.toHaveTextContent("from the next deployment");
  });

  it("show a changed domain beside the one that still answers", async () => {
    application = { ...storefrontDetails, domain: "store.example.com" };
    openDashboard(storefrontPage);
    const domain = await detail("Domain");

    expect(within(domain).getByRole("link")).toHaveTextContent(
      /^shop\.example\.com$/,
    );
    expect(
      within(domain).getByText("store.example.com from the next deployment"),
    ).toBeInTheDocument();
  });

  it("show an application never deployed, without a link to it", async () => {
    application = {
      ...storefrontDetails,
      status: "created",
      routed_domain: null,
      url: null,
      last_deployed_at: null,
    };
    openDashboard(storefrontPage);
    const domain = await detail("Domain");

    expect(domain).toHaveTextContent(
      "shop.example.com from the next deployment",
    );
    expect(within(domain).queryByRole("link")).not.toBeInTheDocument();
    expect(await detail("Last deployed")).toHaveTextContent("Never");
  });

  it.each([
    ["UTC", "3:15"],
    ["Asia/Kolkata", "8:45"],
  ])(
    "show the last deployment in the viewer's time zone, %s",
    async (zone, time) => {
      vi.stubEnv("TZ", zone);
      openDashboard(storefrontPage);

      const deployed = within(await detail("Last deployed")).getByRole("time");
      expect(deployed).toHaveTextContent(time);
      expect(deployed).toHaveAttribute("datetime", "2026-03-01T03:15:00Z");
    },
  );

  it("hold a variable's value only while it is revealed", async () => {
    openDashboard(storefrontPage);
    const variables = within(await detail("Environment variables"));

    expect(variables.getByText("API_KEY")).toBeInTheDocument();
    expect(variables.getByText("REGION")).toBeInTheDocument();
    // One mask for both values, whose lengths differ
    expect(variables.getAllByText("••••••••")).toHaveLength(2);
    expect(document.documentElement.outerHTML).not.toContain("k-93f1c07ab2");
    expect(document.documentElement.outerHTML).not.toContain("eu-west");

    fireEvent.click(variables.getByRole("button", { name: "Reveal API_KEY" }));
    expect(variables.getByText("k-93f1c07ab2")).toBeInTheDocument();
    expect(document.documentElement.outerHTML).not.toContain("eu-west");

    fireEvent.click(variables.getByRole("button", { name: "Hide API_KEY" }));
    expect(document.documentElement.outerHTML).not.toContain("k-93f1c07ab2");
  });

  it("mask the values again when the address leads to another application", async () => {
    openDashboard(storefrontPage);
    fireEvent.click(
      await screen.findByRole("button", { name: "Reveal API_KEY" }),
    );

    act(() => {
      window.history.pushState(
        {},
        "",
        `${shopPage}/applications/${checkoutDetails.id}`,
      );
      window.dispatchEvent(new PopStateEvent("popstate"));
    });

    await screen.findByRole("heading", { name: "Checkout" });
    expect(
      screen.getByRole("button", { name: "Reveal API_KEY" }),
    ).toBeInTheDocument();
    expect(document.documentElement.outerHTML).not.toContain("k-5d20e8461f");
  });

  it("say when there are no environment variables", async () => {
    application = { ...storefrontDetails, env_vars: {} };
    openDashboard(storefrontPage);

    expect(await detail("Environment variables")).toHaveTextContent("None");
  });

  it("link an https repository, in a new tab", async () => {
    openDashboard(storefrontPage);

    const link = within(await detail("Repository")).getByRole("link", {
      name: "https://github.com/acme/storefront",
    });
    expect(link).toHaveAttribute("href", "https://github.com/acme/storefront");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noreferrer");
  });

  it.each([
    "git@github.com:acme/storefront.git",
    "javascript:alert(1)",
    "http://github.com/acme/storefront",
  ])("show the repository '%s' as text alone", async (address) => {
    application = { ...storefrontDetails, git_url: address };
    openDashboard(storefrontPage);
    const repository = await detail("Repository");

    expect(repository).toHaveTextContent(address);
    expect(within(repository).queryByRole("link")).not.toBeInTheDocument();
  });

  it("give way to the reason they cannot be shown, and the way back", async () => {
    openDashboard(`${shopPage}/applications/${missingId}`);

    const page = within(await screen.findByRole("main"));
    expect(await page.findByText(notFound)).toBeInTheDocument();
    expect(
      page.getByRole("link", { name: "Back to applications" }),
    ).toHaveAttribute("href", shopPage);
  });

  it("only read from the API when the address holds another path as the id", async () => {
    openDashboard(`${shopPage}/applications/..%2Fauth%2Flogout`);

    // Lets the page send its requests before they are looked at
    await waitFor(() =>
      expect(mockFetch).toHaveBeenCalledWith(
        expect.stringContaining("logout"),
        expect.anything(),
      ),
    );
    expect(
      mockFetch.mock.calls.filter(([, init]) => init?.method !== "GET"),
    ).toEqual([]);
  });
});
