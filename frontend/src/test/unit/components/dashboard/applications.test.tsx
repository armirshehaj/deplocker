import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  creationRequests,
  expectDialogToAwait,
  expectDialogToKeep,
  expectErrorUnder,
  holdAnswer,
  mockFetch,
  openDashboard,
  organization,
  sentBody,
  shop,
  storefront,
  stubAPI,
  submitDialog,
} from "./helpers";

const checkout = {
  ...storefront,
  id: "1f4d8a90-7c3b-4e21-9f6a-5b6c7d8e9f05",
  name: "Checkout",
  slug: "checkout",
  description: "Takes the payments",
  git_url: "https://github.com/acme/checkout",
  port: 3000,
  domain: "pay.example.com",
  status: "created",
};

const checkoutEntries = {
  Name: "Checkout",
  Description: "Takes the payments",
  "Repository URL": "https://github.com/acme/checkout",
  Port: "3000",
  Domain: "pay.example.com",
};

const shopPage = `/dashboard/projects/${shop.id}`;
const missingId = "00000000-0000-4000-8000-000000000000";
const notFound = `Project '${missingId}' was not found!`;

let applications: object[];
let answerCreation: () => Response | Promise<Response>;

function submitNewApplication(entries: Record<string, string>) {
  return submitDialog("Create application", entries);
}

describe("A project's applications", () => {
  beforeEach(() => {
    applications = [storefront];
    stubAPI({
      [`GET /projects?org_id=${organization.id}`]: () => Response.json([shop]),
      [`GET /projects/${shop.id}`]: () => Response.json(shop),
      [`GET /applications?project_id=${shop.id}`]: () =>
        Response.json(applications),
      "POST /applications": () => answerCreation(),
      [`GET /projects/${missingId}`]: () =>
        Response.json({ detail: notFound }, { status: 404 }),
      [`GET /applications?project_id=${missingId}`]: () => Response.json([]),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("opens from the projects list", async () => {
    openDashboard("/dashboard/projects");
    fireEvent.click(await screen.findByRole("link", { name: "Shop" }));

    expect(
      await screen.findByRole("heading", { name: "Shop" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("Storefront")).toBeInTheDocument();
    expect(screen.getByText("The pages customers see")).toBeInTheDocument();
    expect(screen.getByText("shop.example.com")).toBeInTheDocument();
    expect(screen.getByText("running")).toBeInTheDocument();
  });

  it("lists an application saved without a domain", async () => {
    applications = [storefront, { ...checkout, domain: "" }];
    openDashboard(shopPage);

    expect(await screen.findByText("Storefront")).toBeInTheDocument();
    expect(screen.getByText("Checkout")).toBeInTheDocument();
  });

  it("creates an application and shows it in the list", async () => {
    answerCreation = () => {
      applications = [storefront, checkout];
      return Response.json(checkout, { status: 201 });
    };
    openDashboard(shopPage);
    await submitNewApplication(checkoutEntries);

    expect(await screen.findByText("Takes the payments")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      await screen.findByText("Application 'Checkout' was created."),
    ).toBeInTheDocument();
    expect(sentBody()).toEqual({
      project_id: shop.id,
      name: "Checkout",
      description: "Takes the payments",
      git_url: "https://github.com/acme/checkout",
      branch: "main",
      dockerfile_path: "./Dockerfile",
      port: 3000,
      env_vars: {},
      domain: "pay.example.com",
    });
  });

  it("drops the spaces around an entry", async () => {
    answerCreation = () => Response.json(checkout, { status: 201 });
    openDashboard(shopPage);
    await submitNewApplication({
      ...checkoutEntries,
      "Repository URL": " https://github.com/acme/checkout ",
      Domain: " pay.example.com ",
    });

    await screen.findByText("Application 'Checkout' was created.");
    expect(sentBody()).toMatchObject({
      git_url: "https://github.com/acme/checkout",
      domain: "pay.example.com",
    });
  });

  it("shows a malformed domain under Domain and keeps the entries", async () => {
    const malformed =
      "Domain must be a full hostname, such as shop.example.com";
    const entries = { ...checkoutEntries, Domain: "pay" };
    answerCreation = () =>
      Response.json(
        {
          detail: [
            {
              type: "value_error",
              loc: ["body", "domain"],
              msg: `Value error, ${malformed}`,
              input: "pay",
            },
          ],
        },
        { status: 422 },
      );
    openDashboard(shopPage);
    await submitNewApplication(entries);

    await expectErrorUnder("Domain", malformed);
    expect(screen.queryByText(/Value error/)).not.toBeInTheDocument();
    expectDialogToKeep(entries);
  });

  it("shows a taken name under Name", async () => {
    const nameTaken = "The name 'Checkout' is already taken in this project!";
    answerCreation = () =>
      Response.json(
        { detail: [{ type: "taken", loc: ["body", "name"], msg: nameTaken }] },
        { status: 409 },
      );
    openDashboard(shopPage);
    await submitNewApplication(checkoutEntries);

    await expectErrorUnder("Name", nameTaken);
  });

  it("shows each of two errors under its own field, with the cursor in the first", async () => {
    const credentials = "Repository URL must not carry credentials";
    const malformed =
      "Domain must be a full hostname, such as shop.example.com";
    answerCreation = () =>
      Response.json(
        {
          detail: [
            {
              type: "value_error",
              loc: ["body", "git_url"],
              msg: `Value error, ${credentials}`,
            },
            {
              type: "value_error",
              loc: ["body", "domain"],
              msg: `Value error, ${malformed}`,
            },
          ],
        },
        { status: 422 },
      );
    openDashboard(shopPage);
    await submitNewApplication({
      ...checkoutEntries,
      "Repository URL": "https://token@github.com/acme/checkout",
      Domain: "pay",
    });

    await expectErrorUnder("Repository URL", credentials);
    await expectErrorUnder("Domain", malformed);
    expect(screen.getByLabelText("Repository URL")).toHaveFocus();
  });

  it("keeps the dialog open, with Create disabled, until the API answers", async () => {
    const { answer, release } = holdAnswer();
    answerCreation = () => answer;
    openDashboard(shopPage);
    await submitNewApplication(checkoutEntries);

    await expectDialogToAwait(release, checkoutEntries);
  });

  it("shows a refusal as a toast and keeps the entries", async () => {
    const refusal = "This action requires the admin role.";
    answerCreation = () => Response.json({ detail: refusal }, { status: 403 });
    openDashboard(shopPage);
    await submitNewApplication(checkoutEntries);

    const toast = await screen.findByText(refusal);
    expect(screen.getByRole("dialog")).not.toContainElement(toast);
    expectDialogToKeep(checkoutEntries);
  });

  it.each(["", "0", "65536", "80.5", "http"])(
    "refuses the port '%s' before calling the API",
    async (port) => {
      openDashboard(shopPage);
      await submitNewApplication({ ...checkoutEntries, Port: port });

      await expectErrorUnder(
        "Port",
        "The port must be a whole number from 1 to 65535.",
      );
      expect(creationRequests()).toHaveLength(0);
    },
  );

  it("asks for the missing values, and for no description", async () => {
    openDashboard(shopPage);
    await submitNewApplication({ Branch: " ", "Dockerfile path": "" });

    await expectErrorUnder("Name", "Give the application a name.");
    await expectErrorUnder(
      "Repository URL",
      "Give the URL of the application's repository.",
    );
    await expectErrorUnder("Branch", "Give the branch to deploy.");
    await expectErrorUnder(
      "Dockerfile path",
      "Give the path of the Dockerfile.",
    );
    await expectErrorUnder(
      "Domain",
      "Give the domain the application answers on.",
    );
    expect(screen.getByLabelText("Description")).toBeValid();
    expect(creationRequests()).toHaveLength(0);
  });

  it("says why a project cannot be shown, and offers no Create button", async () => {
    openDashboard(`/dashboard/projects/${missingId}`);

    const page = within(await screen.findByRole("main"));
    expect(await page.findByText(notFound)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Create application" }),
    ).not.toBeInTheDocument();
  });

  it("drops one project's data when the address leads to another", async () => {
    openDashboard(shopPage);
    await screen.findByText("Storefront");

    act(() => {
      window.history.pushState({}, "", `/dashboard/projects/${missingId}`);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });

    expect(screen.queryByText("Storefront")).not.toBeInTheDocument();
    const page = within(screen.getByRole("main"));
    expect(await page.findByText(notFound)).toBeInTheDocument();
  });

  it("only reads from the API when the address holds another path as the id", async () => {
    openDashboard("/dashboard/projects/..%2Fauth%2Flogout");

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
