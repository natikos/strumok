import type { components } from "./generated/openapi.ts";

import { markPendingLogout, setAuthSessionState } from "./auth-session";
import { appApiClient, buildApiError } from "./client";

type LoginIn = components["schemas"]["LoginIn"];
export type JoinIn = components["schemas"]["JoinIn"];
export type HouseholdSummary = components["schemas"]["HouseholdSummary"];
export type UserOut = components["schemas"]["UserOut"];
export type UserWithHouseholdsOut = components["schemas"]["UserWithHouseholdsOut"];
type UserPreferencesIn = components["schemas"]["UserPreferencesIn"];

export { ApiError } from "./client";

export async function loginUser(payload: LoginIn): Promise<UserOut> {
  const { data, error, response } = await appApiClient.POST("/auth/login", {
    body: payload,
  });

  if (error) {
    throw buildApiError(response.status, error, response.headers);
  }

  setAuthSessionState(true, data.email_verified, data.access_restricted);
  return data;
}

export async function getJoinableHouseholds(): Promise<HouseholdSummary[]> {
  const { data, response } = await appApiClient.GET("/auth/join/households");

  if (data === undefined) {
    throw buildApiError(response.status, undefined);
  }

  return data;
}

export async function joinAsResident(payload: JoinIn): Promise<UserOut> {
  const { data, error, response } = await appApiClient.POST("/auth/join", {
    body: payload,
  });

  if (error) {
    throw buildApiError(response.status, error, response.headers);
  }

  setAuthSessionState(true, data.email_verified, data.access_restricted);
  return data;
}

export async function getMe(): Promise<UserWithHouseholdsOut> {
  const { data, error, response } = await appApiClient.GET("/auth/me");

  if (error) {
    throw buildApiError(response.status, error);
  }

  setAuthSessionState(true, data.email_verified, data.access_restricted);

  return data;
}

export async function updateMyPreferences(payload: Partial<UserPreferencesIn>): Promise<UserOut> {
  const { data, error, response } = await appApiClient.PATCH("/auth/preferences", {
    body: payload,
  });

  if (error) {
    throw buildApiError(response.status, error);
  }

  return data;
}

export async function logoutUser(): Promise<void> {
  let response: Response;

  try {
    ({ response } = await appApiClient.POST("/auth/logout"));
  } catch (caught: unknown) {
    // fetch throws a TypeError when there is no connection: sign out locally
    // and finish on the server once it is reachable again.
    if (!(caught instanceof TypeError)) {
      throw caught;
    }
    markPendingLogout();
    setAuthSessionState(false, false);
    return;
  }

  if (!response.ok) {
    throw buildApiError(response.status, undefined);
  }

  setAuthSessionState(false, false);
}

export async function sendVerificationEmailLink(): Promise<void> {
  const { error, response } = await appApiClient.POST("/auth/verification-link");

  if (!response.ok) {
    throw buildApiError(response.status, error);
  }
}

export async function confirmEmailVerification(token: string): Promise<UserOut> {
  const { data, error, response } = await appApiClient.POST("/auth/verify-email", {
    body: { token },
  });

  if (error) {
    throw buildApiError(response.status, error);
  }

  setAuthSessionState(true, data.email_verified, data.access_restricted);
  return data;
}

export async function changePassword(payload: {
  current_password: string;
  new_password: string;
}): Promise<void> {
  const { error, response } = await appApiClient.POST("/auth/password", { body: payload });

  if (!response.ok) {
    throw buildApiError(response.status, error, response.headers);
  }
}

export async function requestEmailChange(payload: {
  current_password: string;
  new_email: string;
}): Promise<void> {
  const { error, response } = await appApiClient.POST("/auth/email", { body: payload });

  if (!response.ok) {
    throw buildApiError(response.status, error, response.headers);
  }
}

export async function confirmEmailChange(token: string): Promise<void> {
  const { error, response } = await appApiClient.POST("/auth/confirm-email-change", {
    body: { token },
  });

  if (!response.ok) {
    throw buildApiError(response.status, error);
  }

  // Every session is revoked on change, this one included.
  setAuthSessionState(false, false);
}

export async function requestPasswordReset(email: string): Promise<void> {
  const { error, response } = await appApiClient.POST("/auth/password-reset/request", {
    body: { email },
  });

  if (!response.ok) {
    throw buildApiError(response.status, error);
  }
}

// Also the set-password step of an invite; either way the backend signs the user in.
export async function confirmPasswordReset(token: string, password: string): Promise<UserOut> {
  const { data, error, response } = await appApiClient.POST("/auth/password-reset/confirm", {
    body: { password, token },
  });

  if (error) {
    throw buildApiError(response.status, error);
  }

  setAuthSessionState(true, data.email_verified, data.access_restricted);
  return data;
}
