const authView = document.querySelector("#auth-view");
const chatView = document.querySelector("#chat-view");
const authForm = document.querySelector("#auth-form");
const authMessage = document.querySelector("#auth-message");
const chatNotice = document.querySelector("#chat-notice");
const messagesView = document.querySelector("#messages");
const sessionList = document.querySelector("#session-list");
const promptInput = document.querySelector("#prompt");
const sendButton = document.querySelector("#send-button");
const authTabs = {
  login: document.querySelector("#login-tab"),
  register: document.querySelector("#register-tab"),
};

let authMode = "login";
let accessToken = sessionStorage.getItem("agent-token");
let currentUser = sessionStorage.getItem("agent-username");
let currentSessionId = null;
let currentSessions = [];
let sending = false;

function showMessage(element, message, kind = "") {
  element.textContent = message;
  element.className = element === authMessage ? `notice ${kind}` : `chat-notice ${kind}`;
}

async function request(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (accessToken) headers.set("Authorization", `Bearer ${accessToken}`);
  if (options.body !== undefined) headers.set("Content-Type", "application/json");
  const response = await fetch(path, {
    ...options,
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  if (response.status === 204) return null;
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(result.detail || `Request failed (${response.status})`);
  }
  return result;
}

function setAuthMode(mode) {
  authMode = mode;
  const registering = mode === "register";
  document.querySelector("#auth-title").textContent =
    registering ? "Create your account" : "Welcome back";
  document.querySelector("#auth-description").textContent =
    registering ? "Create an account to start a private conversation." :
      "Sign in to continue your conversations.";
  document.querySelector("#auth-submit").textContent =
    registering ? "Create account" : "Sign in";
  document.querySelector("#password").autocomplete =
    registering ? "new-password" : "current-password";
  document.querySelector("#password-hint").hidden = !registering;
  document.querySelector("#password").minLength = registering ? 12 : 1;
  for (const [name, tab] of Object.entries(authTabs)) {
    tab.classList.toggle("active", name === mode);
    tab.setAttribute("aria-selected", String(name === mode));
  }
  showMessage(authMessage, "");
}

function showAuthenticatedView() {
  authView.hidden = true;
  chatView.hidden = false;
  document.querySelector("#account-label").textContent = currentUser || "";
  document.querySelector("#account-label").hidden = false;
}

function showAuthenticationView() {
  accessToken = null;
  currentUser = null;
  currentSessionId = null;
  sessionStorage.removeItem("agent-token");
  sessionStorage.removeItem("agent-username");
  chatView.hidden = true;
  authView.hidden = false;
  document.querySelector("#account-label").hidden = true;
}

function renderMessages(messages) {
  messagesView.replaceChildren();
  if (!messages.length) {
    const welcome = document.createElement("div");
    welcome.className = "welcome";
    welcome.innerHTML =
      '<div class="welcome-icon" aria-hidden="true">✦</div>' +
      "<h2>What would you like to explore?</h2>" +
      "<p>Ask a question to start. This agent currently responds with text only; workspace tools are not enabled.</p>";
    messagesView.append(welcome);
    return;
  }
  for (const message of messages) {
    if (message.role !== "user" && message.role !== "assistant") continue;
    const bubble = document.createElement("article");
    bubble.className = `message ${message.role}`;
    const content = typeof message.content === "string"
      ? message.content
      : (Array.isArray(message.content)
        ? message.content.filter(part => part.type === "text")
          .map(part => part.text).join("\n")
        : "");
    bubble.textContent = content;
    messagesView.append(bubble);
  }
  messagesView.scrollTop = messagesView.scrollHeight;
}

function addMessage(role, text, pending = false) {
  const bubble = document.createElement("article");
  bubble.className = `message ${role}${pending ? " pending" : ""}`;
  bubble.textContent = text;
  messagesView.append(bubble);
  messagesView.scrollTop = messagesView.scrollHeight;
  return bubble;
}

async function loadSession(sessionId) {
  const session = await request(`/sessions/${encodeURIComponent(sessionId)}`);
  currentSessionId = session.id;
  document.querySelector("#conversation-title").textContent = session.title;
  renderMessages(session.messages || []);
  for (const button of sessionList.querySelectorAll(".session-button")) {
    button.classList.toggle("active", button.dataset.sessionId === sessionId);
  }
}

async function refreshSessions(selectId = null) {
  const result = await request("/sessions");
  currentSessions = result.sessions || [];
  sessionList.replaceChildren();
  for (const session of currentSessions) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "session-button";
    button.dataset.sessionId = session.id;
    button.textContent = session.title || "New conversation";
    button.title = session.title || "New conversation";
    button.addEventListener("click", () => loadSession(session.id)
      .catch(error => showMessage(chatNotice, error.message, "error")));
    sessionList.append(button);
  }
  const targetId = selectId || currentSessionId || currentSessions[0]?.id;
  if (targetId && currentSessions.some(item => item.id === targetId)) {
    await loadSession(targetId);
  } else if (currentSessions.length) {
    await loadSession(currentSessions[0].id);
  } else {
    await createSession();
  }
}

async function createSession() {
  const session = await request("/sessions", {
    method: "POST",
    body: { title: "New conversation" },
  });
  currentSessionId = session.id;
  await refreshSessions(session.id);
}

async function streamTurn(sessionId, prompt, bubble) {
  const result = await request(
    `/sessions/${encodeURIComponent(sessionId)}/turns`,
    { method: "POST", body: { prompt } },
  );
  const response = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(result.turn_id)}/events`,
    { headers: { Authorization: `Bearer ${accessToken}` } },
  );
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || `Event stream failed (${response.status})`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let eventName = "";
  let assistantBubble = bubble;

  function consumeBlock(block) {
    let dataText = "";
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith("event:")) eventName = line.slice(6).trim();
      if (line.startsWith("data:")) dataText += line.slice(5).trim();
    }
    if (!dataText) return;
    const data = JSON.parse(dataText);
    if (eventName === "assistant.message") {
      const target = assistantBubble || addMessage("assistant", "");
      target.textContent = data.content;
      assistantBubble = target;
      messagesView.scrollTop = messagesView.scrollHeight;
    } else if (eventName === "turn.failed") {
      throw new Error(data.error || "The agent turn failed");
    } else if (eventName === "turn.cancelled") {
      throw new Error("The agent turn was cancelled");
    }
    eventName = "";
  }

  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
      const blocks = buffer.split(/\r?\n\r?\n/);
      buffer = blocks.pop() || "";
      for (const block of blocks) consumeBlock(block);
      if (done) break;
    }
    if (buffer.trim()) consumeBlock(buffer);
    bubble.classList.remove("pending");
  } finally {
    reader.releaseLock();
  }
}

authTabs.login.addEventListener("click", () => setAuthMode("login"));
authTabs.register.addEventListener("click", () => setAuthMode("register"));

authForm.addEventListener("submit", async event => {
  event.preventDefault();
  const button = document.querySelector("#auth-submit");
  const username = document.querySelector("#username").value.trim();
  const password = document.querySelector("#password").value;
  button.disabled = true;
  showMessage(authMessage, authMode === "register" ? "Creating account…" : "Signing in…");
  try {
    if (authMode === "register") {
      await request("/auth/register", { method: "POST", body: { username, password } });
    }
    const result = await request("/auth/login", {
      method: "POST",
      body: { username, password },
    });
    accessToken = result.access_token;
    currentUser = result.user.username;
    sessionStorage.setItem("agent-token", accessToken);
    sessionStorage.setItem("agent-username", currentUser);
    showAuthenticatedView();
    await refreshSessions();
  } catch (error) {
    showMessage(authMessage, error.message, "error");
  } finally {
    button.disabled = false;
  }
});

document.querySelector("#new-session").addEventListener("click", () => {
  createSession().catch(error => showMessage(chatNotice, error.message, "error"));
});

document.querySelector("#logout").addEventListener("click", async () => {
  try {
    await request("/auth/logout", { method: "POST" });
  } catch (error) {
    showMessage(chatNotice, `Signed out locally; server revocation failed: ${error.message}`, "error");
  } finally {
    showAuthenticationView();
    setAuthMode("login");
  }
});

document.querySelector("#chat-form").addEventListener("submit", async event => {
  event.preventDefault();
  const prompt = promptInput.value.trim();
  if (!prompt || sending || !currentSessionId) return;
  const sessionId = currentSessionId;
  addMessage("user", prompt);
  const waitingBubble = addMessage("assistant", "Thinking…", true);
  promptInput.value = "";
  sending = true;
  sendButton.disabled = true;
  showMessage(chatNotice, "");
  try {
    await streamTurn(sessionId, prompt, waitingBubble);
    await refreshSessions(sessionId);
  } catch (error) {
    waitingBubble.remove();
    showMessage(chatNotice, error.message, "error");
    if (error.message.includes("token") || error.message.includes("Authentication")) {
      showAuthenticationView();
      setAuthMode("login");
    }
  } finally {
    sending = false;
    sendButton.disabled = false;
    promptInput.focus();
  }
});

promptInput.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    document.querySelector("#chat-form").requestSubmit();
  }
});

async function initialize() {
  setAuthMode("login");
  if (!accessToken) {
    showAuthenticationView();
    return;
  }
  try {
    showAuthenticatedView();
    await refreshSessions();
  } catch {
    showAuthenticationView();
  }
}

initialize();
