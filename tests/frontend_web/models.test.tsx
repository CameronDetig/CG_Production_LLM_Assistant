import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../../frontend_web/src/App";
import { getModels, streamChat } from "../../frontend_web/src/api";

vi.mock("../../frontend_web/src/auth", () => ({
  readSession: () => ({ email: "artist@example.test" }),
  loadConfig: async () => ({ cognitoClientId: "web" }),
}));
vi.mock("../../frontend_web/src/api", () => ({
  listConversations: async () => [],
  warmUpBackend: async () => {},
  getFilterOptions: async () => ({ shows: [], file_types: [] }),
  getModels: vi.fn(),
  streamChat: vi.fn(),
}));

afterEach(() => { cleanup(); vi.clearAllMocks(); });

it("starts on 120B and sends a newly selected model with the next turn", async () => {
  HTMLElement.prototype.scrollIntoView = vi.fn();
  vi.mocked(getModels).mockResolvedValue({
    default: "gpt-oss-120b",
    models: [
      { id: "gpt-oss-120b", label: "OpenAI gpt-oss-120b" },
      { id: "gpt-oss-20b", label: "OpenAI gpt-oss-20b" },
    ],
  });
  render(<App />);
  const picker = await screen.findByRole("button", { name: /Choose model, current model: OpenAI gpt-oss-120b/ });
  fireEvent.click(picker);
  expect(screen.getByRole("button", { name: "OpenAI gpt-oss-120b" })).toHaveAttribute("aria-pressed", "true");
  fireEvent.keyDown(picker, { key: "Escape" });
  expect(picker).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(picker);
  fireEvent.click(screen.getByRole("button", { name: "OpenAI gpt-oss-20b" }));
  expect(picker).toHaveAccessibleName(/current model: OpenAI gpt-oss-20b/);
  expect(picker).toHaveFocus();
  expect(picker).toHaveAttribute("aria-expanded", "false");
  fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Find my assets" } });
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await waitFor(() => expect(streamChat).toHaveBeenCalledWith(
    expect.anything(), { query: "Find my assets", model: "gpt-oss-20b" }, expect.any(Function), expect.anything(),
  ));
});
