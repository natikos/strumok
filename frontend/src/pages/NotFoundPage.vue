<template>
  <AuthLayout class="not-found-page">
    <section class="not-found" aria-labelledby="not-found-title">
      <svg
        class="not-found__art"
        viewBox="40 8 160 208"
        role="img"
        :aria-label="t('notFound.illustration')"
      >
        <g transform="translate(8 8) scale(0.63)" stroke-linecap="round" stroke-linejoin="round">
          <g class="not-found__rays">
            <line x1="160" y1="24" x2="160" y2="8" />
            <line x1="108" y1="37" x2="99" y2="23" />
            <line x1="212" y1="37" x2="221" y2="23" />
            <line x1="76" y1="78" x2="62" y2="70" />
            <line x1="244" y1="78" x2="258" y2="70" />
          </g>
          <path
            class="not-found__glass"
            d="M160 52C110 52 70 92 70 142C70 176 88 205 112 232C128 250 138 270 138 288H182C182 270 192 250 208 232C232 205 250 176 250 142C250 92 210 52 160 52Z"
          />
          <rect class="not-found__base" x="132" y="282" width="56" height="22" rx="9" />
          <rect class="not-found__base" x="138" y="302" width="44" height="18" rx="8" />
          <path
            class="not-found__wire"
            d="M172 320V304C172 292 182 284 194 284H236C248 284 256 276 256 264V256"
          />
          <rect class="not-found__plug" x="228" y="236" width="52" height="40" rx="20" />
          <line class="not-found__wire" x1="280" y1="248" x2="294" y2="248" />
          <line class="not-found__wire" x1="280" y1="264" x2="294" y2="264" />
          <path class="not-found__bolt" d="M176 108L132 164H166L146 222L194 162H162L176 108Z" />
          <path class="not-found__shine" d="M98 160C98 129 121 101 149 90" />
        </g>
      </svg>

      <p class="not-found__code" aria-hidden="true">404</p>
      <h1 id="not-found-title" class="not-found__title">{{ t("notFound.title") }}</h1>
      <p class="not-found__text">{{ t("notFound.text") }}</p>
      <Button
        as="router-link"
        class="not-found__home"
        :label="t('notFound.home')"
        :to="ROUTES.root"
      />
    </section>
  </AuthLayout>
</template>

<script setup lang="ts">
  import { useI18n } from "vue-i18n";

  import { ROUTES } from "@shared/routing/routes";

  const { t } = useI18n();
</script>

<style scoped lang="scss">
  .not-found {
    @include layout.stack(var(--s-app-space-2));
    align-items: center;
    align-self: center;
    background: var(--s-content-background);
    border: 1px solid var(--s-content-border-color);
    border-radius: var(--s-app-radius-lg);
    box-shadow: 0 1.5rem 3rem -1.5rem color-mix(in srgb, var(--s-primary-900), transparent 70%);
    min-width: 0;
    padding: var(--s-app-space-4) var(--s-app-space-3);
    text-align: center;
    width: 100%;

    &__art {
      display: block;
      margin-bottom: var(--s-app-space-1);
      overflow: visible;
      width: 7rem;
    }

    // Lights off: the emblem in muted tones, briefly flickering back to its
    // lit colours like a failing bulb.
    &__glass,
    &__base,
    &__plug {
      fill: color-mix(in srgb, var(--s-content-secondary-color), transparent 85%);
      stroke: var(--s-content-secondary-color);
      stroke-width: 12;
      transition: fill 0.1s;
    }

    &__glass {
      stroke-width: 14;
    }

    &__wire,
    &__shine {
      fill: none;
      stroke: var(--s-content-secondary-color);
      stroke-width: 12;
    }

    &__shine {
      opacity: 0.4;
      stroke-width: 10;
    }

    &__bolt {
      fill: var(--s-content-border-color);
      stroke: var(--s-content-secondary-color);
      stroke-width: 8;
    }

    &__rays {
      opacity: 0;
      stroke: var(--s-amber-500);
      stroke-width: 10;
    }

    &__rays,
    &__glass,
    &__bolt {
      animation: 10s steps(1, end) infinite;
    }

    &__rays {
      animation-name: not-found-rays;
    }

    &__glass {
      animation-name: not-found-glass;
    }

    &__bolt {
      animation-name: not-found-bolt;
    }

    &__code {
      background: linear-gradient(135deg, var(--s-primary-400), var(--s-primary-700));
      background-clip: text;
      color: transparent;
      font-size: 4.5rem;
      font-weight: 800;
      letter-spacing: -0.04em;
      line-height: 1;
      margin: 0;
    }

    &__title {
      color: var(--s-content-color);
      font-size: 1.375rem;
      margin: 0;
      overflow-wrap: anywhere;
    }

    &__text {
      color: var(--s-content-secondary-color);
      line-height: 1.5;
      margin: 0;
      max-width: 24rem;
      overflow-wrap: anywhere;
    }

    &__home {
      margin-top: var(--s-app-space-2);
      text-decoration: none;
      width: 100%;
    }

    @include layout.respond-to("sm") {
      padding: var(--s-app-space-6) var(--s-app-space-5);

      &__code {
        font-size: 6rem;
      }

      &__home {
        width: auto;
      }
    }

    @media (prefers-reduced-motion: reduce) {
      &__rays,
      &__glass,
      &__bolt {
        animation: none;
      }
    }
  }

  // Off almost all the time; two quick flashes near the end of each cycle.
  @keyframes not-found-rays {
    0%,
    88%,
    91%,
    93%,
    100% {
      opacity: 0;
    }

    89%,
    92% {
      opacity: 1;
    }
  }

  @keyframes not-found-glass {
    0%,
    88%,
    91%,
    93%,
    100% {
      fill: color-mix(in srgb, var(--s-content-secondary-color), transparent 85%);
    }

    89%,
    92% {
      fill: var(--s-primary-100);
    }
  }

  @keyframes not-found-bolt {
    0%,
    88%,
    91%,
    93%,
    100% {
      fill: var(--s-content-border-color);
    }

    89%,
    92% {
      fill: var(--s-amber-500);
    }
  }
</style>
