import { expect, test } from "./fixtures";

test("an unknown address shows the not-found page with a way home", async ({ page }) => {
  await page.goto("/no-such-page");

  await expect(page.getByRole("heading", { name: "Сторінку не знайдено" })).toBeVisible();
  await expect(page.getByRole("link", { name: "На головну" })).toHaveAttribute("href", "/");
});
