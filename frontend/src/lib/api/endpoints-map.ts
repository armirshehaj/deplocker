import { RequestParams } from "./types";

const jsonPayloadHeader = {
  "Content-Type": "application/json",
};

export const parameterLessEndpoints: Record<string, RequestParams> = {
  [`${API_URL}/auth/register`]: {
    method: "POST",
    public: true,
    headers: {
      ...jsonPayloadHeader,
    },
  },
  [`${API_URL}/auth/login`]: {
    method: "POST",
  },
  [`${API_URL}/auth/account/email`]: {
    method: "POST",
    public: true,
    headers: {
      ...jsonPayloadHeader,
    },
  },
  [`${API_URL}/auth/passkeys/login/options`]: {
    method: "POST",
  },
  [`${API_URL}/auth/passkeys/login`]: {
    method: "POST",
    headers: {
      ...jsonPayloadHeader,
    },
  },
  [`${API_URL}/auth/passkeys/register/options`]: {
    method: "POST",
  },
  [`${API_URL}/auth/passkeys/register`]: {
    method: "POST",
    headers: {
      ...jsonPayloadHeader,
    },
  },
  [`${API_URL}/health`]: {
    method: "GET",
    public: true,
  },
  [`${API_URL}/auth/session/check`]: {
    method: "GET",
  },
  [`${API_URL}/projects`]: {
    method: "POST",
    headers: {
      ...jsonPayloadHeader,
    },
  },
  [`${API_URL}/applications`]: {
    method: "POST",
    headers: {
      ...jsonPayloadHeader,
    },
  },
  [`${API_URL}/orgs`]: {
    method: "GET",
  },
};

export const parameteredEndpoints: Record<string, RequestParams> = {
  [`${API_URL}/auth/check-username?username=:username`]: {
    method: "GET",
    public: true,
  },
  [`${API_URL}/auth/account/confirm?email=:email&token=:token`]: {
    method: "POST",
    public: true,
  },
  [`${API_URL}/auth/account/confirm/retry?email=:email`]: {
    method: "POST",
    public: true,
  },
  [`${API_URL}/auth/logout`]: {
    method: "POST",
  },
  [`${API_URL}/projects?org_id=:org_id`]: {
    method: "GET",
  },
  [`${API_URL}/projects/:id`]: {
    method: "GET",
  },
  [`${API_URL}/applications?project_id=:project_id`]: {
    method: "GET",
  },
  [`${API_URL}/applications/:id`]: {
    method: "GET",
  },
  [`${API_URL}/applications/:id/deploy`]: {
    method: "POST",
  },
  [`${API_URL}/deployments?org_id=:org_id`]: {
    method: "GET",
  },
  [`${API_URL}/deployments/:id`]: {
    method: "GET",
  },
};

export function resolveEndpointConfig(url: string): RequestParams {
  if (parameterLessEndpoints[url]) return parameterLessEndpoints[url];

  const path = url.replace(API_URL, "");

  for (const [pattern, config] of Object.entries(parameteredEndpoints)) {
    const relativePattern = pattern.replace(API_URL, "");

    // Matches the whole path: each :param is one path segment, and the query
    // string's `?` is literal
    const regex = new RegExp(
      `^${relativePattern.replace(/:\w+/g, "[^/]+").replace("?", "\\?")}$`,
    );

    if (regex.test(path)) return config;
  }

  throw new Error(`Configuration not found for the endpoint: ${url}`);
}
