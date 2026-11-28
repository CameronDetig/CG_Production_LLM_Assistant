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
      { id: "gpt-6-luna", label: "OpenAI GPT-6 Luna" },
    ],
  });
  render(<App />);
  const picker = await screen.findByRole("combobox", { name: "Model" });
  await waitFor(() => expect(picker).toHaveValue("gpt-oss-120b"));
  fireEvent.change(picker, { target: { value: "gpt-6-luna" } });
  fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Find my assets" } });
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await waitFor(() => expect(streamChat).toHaveBeenCalledWith(
    expect.anything(), { query: "Find my assets", model: "gpt-6-luna" }, expect.any(Function), expect.anything(),
  ));
});
