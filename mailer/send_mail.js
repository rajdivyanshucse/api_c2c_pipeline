"use strict";

const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const dotenv = require("dotenv");
const nodemailer = require("nodemailer");

const ROOT_ENV_PATH = path.resolve(__dirname, "..", ".env");

// Load root .env quietly without printing banners/secrets to stdout
function loadRootEnv() {
  if (!fs.existsSync(ROOT_ENV_PATH)) {
    return;
  }
  const origLog = console.log;
  console.log = () => {};
  try {
    dotenv.config({ path: ROOT_ENV_PATH, override: false });
  } finally {
    console.log = origLog;
  }
}

function normalizeMessageId(raw) {
  if (!raw || typeof raw !== "string") {
    return "";
  }
  const clean = raw.trim();
  if (!clean) {
    return "";
  }
  const withStart = clean.startsWith("<") ? clean : `<${clean}`;
  return withStart.endsWith(">") ? withStart : `${withStart}>`;
}

function normalizeAddressList(value) {
  if (!value) {
    return [];
  }
  if (Array.isArray(value)) {
    return value.map((item) => String(item).trim()).filter(Boolean);
  }
  if (typeof value === "string") {
    return value
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  }
  return [];
}

function sanitizeError(err, secret) {
  let msg = err && err.message ? String(err.message) : String(err || "Unknown error");
  if (secret) {
    msg = msg.split(secret).join("[REDACTED]");
  }
  return msg;
}

function readStdin() {
  return new Promise((resolve, reject) => {
    let data = "";
    process.stdin.setEncoding("utf8");
    process.stdin.on("data", (chunk) => {
      data += chunk;
    });
    process.stdin.on("end", () => resolve(data));
    process.stdin.on("error", reject);
  });
}

async function parseArgsAndPayload() {
  const args = process.argv.slice(2);
  let dryRunFlag = false;
  let rawJson = "";

  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i];
    if (arg === "--dry-run") {
      dryRunFlag = true;
    } else if (arg === "--payload" && i + 1 < args.length) {
      rawJson = args[i + 1];
      i += 1;
    } else if (arg === "--file" && i + 1 < args.length) {
      rawJson = fs.readFileSync(args[i + 1], "utf8");
      i += 1;
    } else if (arg.startsWith("{") && !rawJson) {
      rawJson = arg;
    }
  }

  if (!rawJson) {
    rawJson = await readStdin();
  }

  const trimmed = rawJson.trim();
  if (!trimmed) {
    throw new Error("No JSON payload provided via CLI args or stdin.");
  }

  const payload = JSON.parse(trimmed);
  if (!payload || typeof payload !== "object") {
    throw new Error("Payload must be a JSON object.");
  }

  if (dryRunFlag) {
    payload.dryRun = true;
  }
  return payload;
}

function buildMailOptions(payload, senderEmail) {
  const toList = normalizeAddressList(payload.to);
  if (toList.length === 0) {
    throw new Error("Missing required field: 'to'.");
  }

  const subject = payload.subject ? String(payload.subject) : "";
  if (!subject) {
    throw new Error("Missing required field: 'subject'.");
  }

  const text =
    payload.text !== undefined
      ? String(payload.text)
      : payload.body !== undefined
        ? String(payload.body)
        : "";

  const ccList = normalizeAddressList(payload.cc);
  const bccList = normalizeAddressList(payload.bcc);
  const messageId =
    normalizeMessageId(payload.messageId) ||
    `<${crypto.randomUUID()}@api-c2c-pipeline.local>`;

  const mailOptions = {
    from: senderEmail || "dry-run@api-c2c-pipeline.local",
    to: toList.join(", "),
    subject,
    text,
    messageId,
  };

  if (ccList.length > 0) {
    mailOptions.cc = ccList.join(", ");
  }
  if (bccList.length > 0) {
    mailOptions.bcc = bccList.join(", ");
  }

  if (payload.inReplyTo) {
    const normReply = normalizeMessageId(payload.inReplyTo);
    mailOptions.inReplyTo = normReply;
    mailOptions.references = payload.references
      ? normalizeMessageId(payload.references)
      : normReply;
  } else if (payload.references) {
    mailOptions.references = normalizeMessageId(payload.references);
  }

  if (payload.attachmentPath) {
    const attPath = path.resolve(String(payload.attachmentPath));
    if (!fs.existsSync(attPath)) {
      throw new Error(`Attachment file not found: ${attPath}`);
    }
    mailOptions.attachments = [
      {
        filename: payload.attachmentName
          ? String(payload.attachmentName)
          : path.basename(attPath),
        path: attPath,
      },
    ];
  }

  return { mailOptions, toList, ccList, bccList };
}

async function sendViaPort(mailOptions, user, pass, port) {
  const isSsl = port === 465;
  const transporter = nodemailer.createTransport({
    host: "smtp.gmail.com",
    port,
    secure: isSsl,
    requireTLS: !isSsl,
    connectionTimeout: 30000,
    greetingTimeout: 30000,
    socketTimeout: 30000,
    auth: { user, pass },
  });
  return transporter.sendMail(mailOptions);
}

async function main() {
  loadRootEnv();
  const senderEmail = (process.env.GMAIL_EMAIL || "").trim();
  const appPassword = (process.env.GMAIL_APP_PASSWORD || "").trim();

  try {
    const payload = await parseArgsAndPayload();
    const { mailOptions, toList, ccList, bccList } = buildMailOptions(
      payload,
      senderEmail
    );

    const isDryRun =
      payload.dryRun === true ||
      (payload.dryRun === undefined &&
        String(process.env.DRY_RUN || "true").trim().toLowerCase() === "true");

    if (isDryRun) {
      process.stdout.write(
        `${JSON.stringify({
          ok: true,
          dryRun: true,
          transport: "nodemailer",
          messageId: mailOptions.messageId,
          accepted: toList,
          ccCount: ccList.length,
          bccCount: bccList.length,
          hasAttachment: Boolean(mailOptions.attachments && mailOptions.attachments.length),
          attachmentName:
            mailOptions.attachments && mailOptions.attachments[0]
              ? mailOptions.attachments[0].filename
              : null,
          rejected: [],
        })}\n`
      );
      return;
    }

    if (!senderEmail || !appPassword) {
      throw new Error("GMAIL_EMAIL or GMAIL_APP_PASSWORD missing in root .env.");
    }

    let info;
    let usedPort = 587;
    try {
      info = await sendViaPort(mailOptions, senderEmail, appPassword, 587);
    } catch (_err587) {
      usedPort = 465;
      info = await sendViaPort(mailOptions, senderEmail, appPassword, 465);
    }

    const finalMsgId = normalizeMessageId(info.messageId || mailOptions.messageId);
    process.stdout.write(
      `${JSON.stringify({
        ok: true,
        dryRun: false,
        transport: "nodemailer",
        port: usedPort,
        messageId: finalMsgId,
        accepted: info.accepted || toList,
        rejected: info.rejected || [],
      })}\n`
    );
  } catch (err) {
    process.stderr.write(
      `${JSON.stringify({
        ok: false,
        error: sanitizeError(err, appPassword),
      })}\n`
    );
    process.exit(1);
  }
}

main();
