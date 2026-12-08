import PrimeVue from "primevue/config";
import ConfirmationService from "primevue/confirmationservice";
import ToastService from "primevue/toastservice";
import { registerSW } from "virtual:pwa-register";
import { createApp } from "vue";
import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router";

import { i18n } from "@features/i18n";
import { captureInstallPrompt } from "@features/pwa/useInstallPrompt";
import {
  flushPendingLogout,
  getAuthSessionState,
  initAuthSession,
  setAuthSessionState,
} from "@shared/api/auth-session";
import { registerSessionExpiredHandler } from "@shared/api/client";
import { primeVueLocale } from "@shared/primevue-locale";
import { ROUTES } from "@shared/routing/routes";

import App from "./App.vue";
import AppPreset from "./preset";
import "./style.scss";

const app = createApp(App);

registerSW();
captureInstallPrompt();

const routes: RouteRecordRaw[] = [
  {
    component: () => import("@/layouts/AppLayout.vue"),
    meta: { authRequired: true },
    path: ROUTES.root,
    children: [
      { component: () => import("@pages/dashboard/DashboardPage.vue"), path: "" },
      { component: () => import("@pages/history/UsageHistoryPage.vue"), path: ROUTES.history },
      { component: () => import("@pages/settings/SettingsPage.vue"), path: ROUTES.settings },
      { component: () => import("@pages/admin/AdminPage.vue"), path: ROUTES.admin },
    ],
  },
  {
    component: () => import("@pages/auth/AuthPage.vue"),
    meta: { guestOnly: true },
    path: ROUTES.auth,
  },
  {
    component: () => import("@pages/auth/ForgotPasswordPage.vue"),
    meta: { guestOnly: true },
    path: ROUTES.forgotPassword,
  },
  {
    component: () => import("@pages/auth/JoinPage.vue"),
    meta: { guestOnly: true },
    path: ROUTES.join,
  },
  {
    component: () => import("@pages/auth/MaintenancePage.vue"),
    meta: { authRequired: true },
    path: ROUTES.maintenance,
  },
  {
    component: () => import("@pages/auth/PrivacyPage.vue"),
    path: ROUTES.privacy,
  },
  {
    component: () => import("@pages/auth/ResetPasswordPage.vue"),
    path: ROUTES.resetPassword,
  },
  {
    component: () => import("@pages/auth/SetPasswordPage.vue"),
    path: ROUTES.setPassword,
  },
  {
    component: () => import("@pages/auth/ConfirmEmailChangePage.vue"),
    path: ROUTES.confirmEmailChange,
  },
  {
    component: () => import("@pages/auth/VerifyEmailPage.vue"),
    meta: { authRequired: true },
    path: ROUTES.verifyEmail,
  },
  {
    component: () => import("@pages/NotFoundPage.vue"),
    path: "/:pathMatch(.*)*",
  },
];

export const router = createRouter({
  history: createWebHistory(),
  routes,
});

const authReady = initAuthSession();

window.addEventListener("online", () => {
  void flushPendingLogout();
});

// A failed login also 401s with a rejected refresh; only a signed-in session
// is cleared and sent to login.
registerSessionExpiredHandler(() => {
  if (!getAuthSessionState().isAuthenticated) {
    return false;
  }

  setAuthSessionState(false, false);
  void router.replace(ROUTES.auth);
  return true;
});

router.beforeEach(async (to) => {
  await authReady;

  const { isAccessRestricted, isAuthenticated, isEmailVerified } = getAuthSessionState();
  const isGoingToVerify = to.path === ROUTES.verifyEmail;
  const isGoingToMaintenance = to.path === ROUTES.maintenance;

  if (isGoingToVerify && typeof to.query["token"] === "string") {
    return true;
  }

  if (to.meta["guestOnly"]) {
    if (!isAuthenticated) {
      return true;
    }

    if (isAccessRestricted) {
      return ROUTES.maintenance;
    }

    return isEmailVerified ? ROUTES.root : ROUTES.verifyEmail;
  }

  if (to.meta["authRequired"]) {
    if (!isAuthenticated) {
      return ROUTES.auth;
    }

    // Soft-launch gate (#397): a gated resident sees the maintenance screen
    // regardless of email verification -- it doesn't matter until they're let in.
    if (isAccessRestricted) {
      return isGoingToMaintenance ? true : ROUTES.maintenance;
    }

    if (isGoingToMaintenance) {
      return ROUTES.root;
    }

    if (!isEmailVerified && !isGoingToVerify) {
      return ROUTES.verifyEmail;
    }

    if (isEmailVerified && isGoingToVerify) {
      return ROUTES.root;
    }

    return true;
  }

  return true;
});

app
  .use(i18n)
  .use(router)
  .use(PrimeVue, {
    locale: primeVueLocale,
    theme: {
      options: {
        darkModeSelector: ".dark",
        prefix: "s",
      },
      preset: AppPreset,
    },
  })
  .use(ToastService)
  .use(ConfirmationService);

app.mount("#app");
