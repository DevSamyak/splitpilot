(() => {
  function getCsrfToken(form) {
    const input = form && form.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : "";
  }

  document.addEventListener("DOMContentLoaded", () => {
    const micButtons = document.querySelectorAll("[data-voice-trigger]");
    if (!micButtons.length) return;

    micButtons.forEach((btn) => {
      const form = btn.closest("form");
      const textarea = form ? form.querySelector("textarea[name='text']") : null;
      const statusEl = form ? form.querySelector("[data-voice-status]") : null;
      const voiceUrl = btn.dataset.voiceUrl || "";
      const voiceMode = btn.dataset.voiceMode || "command";
      if (!form || !textarea || !voiceUrl) return;

      let activeRecorder = null;
      let activeStream = null;
      let activeSpeech = null;
      let liveTranscript = "";
      let isRecording = false;
      let chunks = [];

      function setStatus(msg, isError = false) {
        if (!statusEl) return;
        if (!msg) {
          statusEl.hidden = true;
          statusEl.textContent = "";
          return;
        }
        statusEl.hidden = false;
        statusEl.textContent = msg;
        statusEl.classList.toggle("text-danger", isError);
        statusEl.classList.toggle("text-pilot", !isError);
      }

      function stopSpeech() {
        if (activeSpeech) {
          try {
            activeSpeech.stop();
          } catch (_err) {}
          activeSpeech = null;
        }
      }

      function cleanupStream() {
        if (activeStream) {
          for (const track of activeStream.getTracks()) {
            track.stop();
          }
          activeStream = null;
        }
      }

      function resetButtonState() {
        isRecording = false;
        btn.setAttribute("aria-pressed", "false");
        btn.classList.remove("sp-voice-recording");
      }

      async function uploadVoiceClip(blob, mimeType, fallbackText) {
        const fd = new FormData();
        if (blob && blob.size > 0) {
          const ext = mimeType.includes("mp4") ? "mp4" : mimeType.includes("ogg") ? "ogg" : "webm";
          fd.append("audio", blob, `voice.${ext}`);
        } else if (fallbackText) {
          fd.append("transcript", fallbackText);
        }
        fd.append("mode", voiceMode);
        fd.append("language", "hi-IN");

        setStatus("Processing voice command…");
        try {
          const resp = await fetch(voiceUrl, {
            method: "POST",
            headers: {
              "X-CSRFToken": getCsrfToken(form),
            },
            body: fd,
          });
          const data = await resp.json().catch(() => ({}));
          if (!resp.ok || !data.ok) {
            if (fallbackText) {
              textarea.value = fallbackText.slice(0, 500);
              textarea.dispatchEvent(new Event("input"));
              setStatus(data.error ? `${data.error} Captured live text below — press Send.` : "Edit text and press Send.");
            } else {
              setStatus(data.error || "Could not process voice clip.", true);
            }
            return;
          }
          textarea.value = "";
          textarea.dispatchEvent(new Event("input"));
          setStatus(data.reply || "Voice command sent to Pilot.");
          document.body.dispatchEvent(new CustomEvent("message-sent"));
          window.setTimeout(() => setStatus(""), 4500);
        } catch (_err) {
          if (fallbackText) {
            textarea.value = fallbackText.slice(0, 500);
            textarea.dispatchEvent(new Event("input"));
            setStatus("Network issue during upload — kept transcript below.");
          } else {
            setStatus("Voice upload failed. Type your command instead.", true);
          }
        }
      }

      btn.addEventListener("click", async () => {
        if (isRecording) {
          stopSpeech();
          if (activeRecorder && activeRecorder.state !== "inactive") {
            activeRecorder.stop();
          } else {
            resetButtonState();
            cleanupStream();
            if (liveTranscript.trim()) {
              await uploadVoiceClip(null, "", liveTranscript.trim());
            } else {
              setStatus("");
            }
          }
          return;
        }

        const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
        const canRecordAudio = Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);

        if (!canRecordAudio && !SpeechRecognition) {
          setStatus("Microphone voice input is unavailable in this browser. Type @pilot instead.", true);
          return;
        }

        liveTranscript = "";
        chunks = [];
        isRecording = true;
        btn.setAttribute("aria-pressed", "true");
        btn.classList.add("sp-voice-recording");
        setStatus("Listening… tap mic again to send");

        if (SpeechRecognition) {
          try {
            const speech = new SpeechRecognition();
            speech.lang = "en-IN";
            speech.interimResults = true;
            speech.continuous = true;
            speech.onresult = (event) => {
              let combined = "";
              for (let i = 0; i < event.results.length; i += 1) {
                combined += event.results[i][0].transcript + " ";
              }
              liveTranscript = combined.trim();
              if (liveTranscript) {
                textarea.value = liveTranscript.slice(0, 500);
                textarea.dispatchEvent(new Event("input"));
              }
            };
            speech.onerror = () => {};
            speech.start();
            activeSpeech = speech;
          } catch (_err) {
            activeSpeech = null;
          }
        }

        if (canRecordAudio) {
          try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            if (!isRecording) {
              for (const t of stream.getTracks()) t.stop();
              return;
            }
            activeStream = stream;
            const preferredMime = MediaRecorder.isTypeSupported("audio/webm")
              ? "audio/webm"
              : MediaRecorder.isTypeSupported("audio/mp4")
                ? "audio/mp4"
                : "";
            const recorder = preferredMime ? new MediaRecorder(stream, { mimeType: preferredMime }) : new MediaRecorder(stream);
            activeRecorder = recorder;

            recorder.addEventListener("dataavailable", (evt) => {
              if (evt.data && evt.data.size > 0) chunks.push(evt.data);
            });
            recorder.addEventListener("stop", async () => {
              const mime = recorder.mimeType || preferredMime || "audio/webm";
              const blob = new Blob(chunks, { type: mime });
              activeRecorder = null;
              resetButtonState();
              cleanupStream();
              stopSpeech();
              await uploadVoiceClip(blob, mime, liveTranscript.trim());
            });
            recorder.start();
          } catch (_err) {
            if (!activeSpeech) {
              resetButtonState();
              setStatus("Microphone permission denied.", true);
            }
          }
        }
      });
    });
  });
})();
