import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";
import {
  holdAnswer,
  mockFetch,
  openDashboard,
  organization,
  shop,
  storefront,
  stubAPI,
} from "./helpers";

const deploymentId = "7c1e5b3a-2d4f-4a6b-8c9d-0e1f2a3b4c06";
const storefrontPage = `/dashboard/projects/${shop.id}/applications/${storefront.id}`;
const deployRequest = `POST /applications/${storefront.id}/deploy`;
const readRequest = `GET /deployments/${deploymentId}`;

let applicationStatus: string;
let answerDeploy: () => Response | Promise<Response>;
let answerRead: () => Response | Promise<Response>;

const deployment = (status: string) => ({
  id: deploymentId,
  application_id: storefront.id,
  status,
});

function requests(request: string) {
  return mockFetch.mock.calls.filter(
    ([url, init]) =>
      `${init?.method} ${String(url).replace(API_URL, "")}` === request,
  );
}

const deployButton = () => screen.findByRole("button", { name: "Deploy" });

async function pressDeploy() {
  fireEvent.click(await deployButton());
}

// Lets the time between two reads of the deployment pass
const waitForRead = () => act(() => vi.advanceTimersByTimeAsync(2000));

describe("Deploying an application", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    applicationStatus = "created";
    answerDeploy = () => Response.json(deployment("pending"), { status: 202 });
    answerRead = () => Response.json(deployment("pending"));

    stubAPI({
      [`GET /projects?org_id=${organization.id}`]: () => Response.json([shop]),
      [`GET /projects/${shop.id}`]: () => Response.json(shop),
      [`GET /applications?project_id=${shop.id}`]: () =>
        Response.json([storefront]),
      [`GET /applications/${storefront.id}`]: () =>
        Response.json({
          ...storefront,
          status: applicationStatus,
          env_vars: {},
          routed_domain: null,
          url: null,
          last_deployed_at: null,
        }),
      [deployRequest]: () => answerDeploy(),
      [readRequest]: () => answerRead(),
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("shows the deployment as pending, then each status until it finishes", async () => {
    openDashboard(storefrontPage);
    await pressDeploy();

    expect(await screen.findByText("Deployment: pending")).toBeInTheDocument();
    expect(await deployButton()).toBeDisabled();
    expect(requests(readRequest)).toHaveLength(0);

    answerRead = () => Response.json(deployment("health_checking"));
    await waitForRead();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Deployment: health checking",
    );

    applicationStatus = "running";
    answerRead = () => Response.json(deployment("success"));
    await waitForRead();
    expect(screen.getByRole("status")).toHaveTextContent("Deployment: success");
    expect(await screen.findByText("running")).toBeInTheDocument();
    expect(await deployButton()).toBeEnabled();

    const reads = requests(readRequest).length;
    await waitForRead();
    expect(requests(readRequest)).toHaveLength(reads);
  });

  it("sends one request, however often Deploy is pressed", async () => {
    const { answer, release } = holdAnswer();
    answerDeploy = () => answer;
    openDashboard(storefrontPage);

    await pressDeploy();
    await pressDeploy();
    release(Response.json(deployment("pending"), { status: 202 }));

    expect(await screen.findByText("Deployment: pending")).toBeInTheDocument();
    expect(requests(deployRequest)).toHaveLength(1);
  });

  it("says on the page, not in a toast, that the application is already deploying", async () => {
    const alreadyDeploying = "This application is already deploying";
    answerDeploy = () =>
      Response.json({ detail: alreadyDeploying }, { status: 409 });
    openDashboard(storefrontPage);
    await pressDeploy();

    const page = within(screen.getByRole("main"));
    expect(await page.findByRole("alert")).toHaveTextContent(alreadyDeploying);
    expect(screen.getAllByText(alreadyDeploying)).toHaveLength(1);
    expect(page.getByRole("status")).toBeEmptyDOMElement();
    expect(await deployButton()).toBeEnabled();
  });

  it("can be tried again after a failure", async () => {
    openDashboard(storefrontPage);
    await pressDeploy();
    await screen.findByText("Deployment: pending");

    answerRead = () => Response.json(deployment("failed"));
    await waitForRead();
    expect(screen.getByRole("status")).toHaveTextContent("Deployment: failed");

    await pressDeploy();
    expect(await screen.findByText("Deployment: pending")).toBeInTheDocument();
    expect(requests(deployRequest)).toHaveLength(2);
  });

  it("keeps following the deployment while the API cannot be reached", async () => {
    openDashboard(storefrontPage);
    await pressDeploy();
    await screen.findByText("Deployment: pending");

    answerRead = () => Promise.reject(new TypeError("Failed to fetch"));
    await waitForRead();
    const page = within(screen.getByRole("main"));
    expect(page.getByRole("alert")).toBeInTheDocument();
    expect(page.getByRole("status")).toHaveTextContent("Deployment: pending");

    answerRead = () => Response.json(deployment("building"));
    await waitForRead();
    expect(page.queryByRole("alert")).not.toBeInTheDocument();
    expect(page.getByRole("status")).toHaveTextContent("Deployment: building");
  });

  it("stops following a deployment the API refuses to show", async () => {
    openDashboard(storefrontPage);
    await pressDeploy();
    await screen.findByText("Deployment: pending");

    answerRead = () =>
      Response.json({ detail: "The session has expired" }, { status: 401 });
    await waitForRead();
    expect(
      within(screen.getByRole("main")).getByRole("alert"),
    ).toHaveTextContent("The session has expired");
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(await deployButton()).toBeEnabled();

    const reads = requests(readRequest).length;
    await waitForRead();
    expect(requests(readRequest)).toHaveLength(reads);
  });

  it("stops following the deployment when the page is left", async () => {
    openDashboard(storefrontPage);
    await pressDeploy();
    await screen.findByText("Deployment: pending");

    fireEvent.click(screen.getByRole("link", { name: "Back to applications" }));
    await screen.findByRole("heading", { name: "Shop" });

    const reads = requests(readRequest).length;
    await waitForRead();
    expect(requests(readRequest)).toHaveLength(reads);
  });

  it("ignores an answer that arrives after the page is left", async () => {
    openDashboard(storefrontPage);
    await pressDeploy();
    await screen.findByText("Deployment: pending");

    const { answer, release } = holdAnswer();
    answerRead = () => answer;
    await waitForRead();
    fireEvent.click(screen.getByRole("link", { name: "Back to applications" }));
    await screen.findByRole("heading", { name: "Shop" });

    release(Response.json(deployment("building")));
    await waitForRead();
    expect(requests(readRequest)).toHaveLength(1);
  });
});
