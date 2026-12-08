<template>
  <AuthLayout class="maintenance-page">
    <Card class="maintenance-card">
      <template #content>
        <div class="maintenance-card__content">
          <div class="maintenance-card__badge" aria-hidden="true">
            <span class="maintenance-card__badge-ring"></span>
            <span class="maintenance-card__badge-ring maintenance-card__badge-ring--delay"></span>
            <Wrench class="maintenance-card__icon" aria-hidden="true" />
          </div>

          <Typography class="maintenance-card__title" variant="h1">
            {{ $t("maintenance.title") }}
          </Typography>

          <Typography class="maintenance-card__body" variant="subtitle">
            {{ $t("maintenance.bodyLine1") }}<br />
            {{ $t("maintenance.bodyLine2") }}
          </Typography>

          <Button
            class="maintenance-card__button"
            :label="$t('nav.logout')"
            severity="contrast"
            variant="outlined"
            :disabled="isLoggingOut"
            @click="handleLogout"
          />
        </div>
      </template>
    </Card>
  </AuthLayout>
</template>

<script setup lang="ts">
  import { Wrench } from "@primeicons/vue";
  import { ref } from "vue";
  import { useRouter } from "vue-router";

  import { logoutUser } from "@shared/api/auth";
  import { ROUTES } from "@shared/routing/routes";

  import AuthLayout from "./AuthLayout.vue";

  const router = useRouter();
  const isLoggingOut = ref(false);

  async function handleLogout(): Promise<void> {
    if (isLoggingOut.value) {
      return;
    }

    isLoggingOut.value = true;

    try {
      await logoutUser();
      await router.replace(ROUTES.auth);
    } finally {
      isLoggingOut.value = false;
    }
  }
</script>

<style scoped lang="scss">
  .maintenance-card {
    width: min(100%, 31.25rem);
    overflow: hidden;
    position: relative;

    &::before {
      content: "";
      position: absolute;
      inset: -40% -20% auto -20%;
      height: 12rem;
      background: radial-gradient(
        closest-side,
        color-mix(in srgb, var(--s-primary-color), transparent 78%),
        transparent
      );
      pointer-events: none;
    }
  }

  .maintenance-card__content {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 1.25rem;
    text-align: center;
    position: relative;
  }

  .maintenance-card__badge {
    position: relative;
    display: flex;
    align-items: center;
    justify-content: center;
    width: 4.5rem;
    height: 4.5rem;
    border-radius: 50%;
    background: color-mix(in srgb, var(--s-primary-color), transparent 88%);
    margin-bottom: 0.25rem;
  }

  .maintenance-card__badge-ring {
    position: absolute;
    inset: 0;
    border-radius: 50%;
    border: 1px solid color-mix(in srgb, var(--s-primary-color), transparent 55%);
    animation: maintenance-ping 2.6s cubic-bezier(0, 0, 0.2, 1) infinite;
  }

  .maintenance-card__badge-ring--delay {
    animation-delay: 1.3s;
  }

  .maintenance-card__icon {
    width: 1.875rem;
    height: 1.875rem;
    color: var(--s-primary-color);
    position: relative;
    animation: maintenance-wrench 3.2s ease-in-out infinite;
  }

  .maintenance-card__body {
    max-width: 22rem;
    text-wrap: balance;
    color: color-mix(in srgb, var(--s-content-color), transparent 25%);
  }

  .maintenance-card__button {
    width: 100%;
    min-height: 2.75rem;
  }

  @include layout.respond-to("xs") {
    .maintenance-card__badge {
      width: 5rem;
      height: 5rem;
    }

    .maintenance-card__icon {
      width: 2.125rem;
      height: 2.125rem;
    }
  }

  @keyframes maintenance-ping {
    0% {
      opacity: 0.6;
      transform: scale(1);
    }

    75%,
    100% {
      opacity: 0;
      transform: scale(1.6);
    }
  }

  @keyframes maintenance-wrench {
    0%,
    100% {
      transform: rotate(0deg);
    }

    50% {
      transform: rotate(-12deg);
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .maintenance-card__badge-ring,
    .maintenance-card__icon {
      animation: none;
    }
  }
</style>
