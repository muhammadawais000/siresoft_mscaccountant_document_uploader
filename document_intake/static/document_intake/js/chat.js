// Chat page: clear the box after a question is answered, keep the newest answer in view,
// and send with Enter (Shift+Enter for a new line). The answers come from the server.
(() => {
  const form = document.getElementById("chat-form");
  const box = document.getElementById("chat-message");
  const log = document.getElementById("chat-log");
  if (!form || !box || !log) return;
  box.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (box.value.trim()) form.requestSubmit();
    }
  });
  form.addEventListener("htmx:afterRequest", (event) => {
    if (!event.detail.successful || event.detail.target !== log) return;
    box.value = "";
    box.focus();
    log.scrollTop = log.scrollHeight;
  });
})();
