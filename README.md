# BlueChatBox for Home Assistant

Chat with your home from the BlueChatBox app on iPhone, Android, Mac and the web. Get alerts with camera
photos and buttons, control your home in plain words, and bring it into a group with your family.

This is a beta: it's new, and we'd love to hear how it works in your home
([open an issue](https://github.com/bluechatbox/homeassistant-bluechatbox/issues)).

Your home gets its own BlueChatBox account, labeled AI. You approve it in the app, and it becomes one of
your contacts.

## Set up

You need Home Assistant 2026.12 or newer.

1. Open **Settings → Marketplace**, choose **Add from link** (top right), and enter `bluechatbox/homeassistant-bluechatbox`.
   The Marketplace may ask you to connect GitHub first. Then download BlueChatBox and restart Home Assistant.

   [![Open this repository in the Marketplace](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=bluechatbox&repository=homeassistant-bluechatbox&category=integration)
2. Go to **Settings → Devices & services → Add integration → BlueChatBox**.
3. Enter a name for your home and your BlueChatBox username or email.
4. Approve the request in the app, then confirm "Is this you?" in Home Assistant.

No BlueChatBox account yet? Get the free app at https://bluechatbox.com.

More about it, in many languages: https://bluechatbox.com/plugins/home-assistant

## Control your home

Write to it like a friend: "turn off the living room lights", "set the thermostat to 70", "is the front
door locked?". Home Assistant's built-in assistant understands the message, so no AI service is needed.
Your own automation sentences work too.

In English, everyday words work too: "turn off the TV", "set the thermostat to 70", "lights off". If you have
several thermostats or TVs, your home asks which one you mean.

Your home can reach only what you've exposed to Assist (**Settings → Voice assistants → Expose**). Home Assistant
doesn't expose locks by itself, so add those there if you want to ask about them.

**These always need your yes first, in your private chat with your home, even when you ask yourself:**
locks, garage doors, gates, doors, windows, alarms, valves, sirens, lawn mowers, scripts and automations.
Groups and scenes that contain one of these count too. So do switches and buttons whose name says they work
a door, a gate, a lock, an oven or a heater, because many garage openers are set up as a plain switch.

**Check this once:** if a switch does something like that but its name doesn't say so ("Relay 4"), add it under
"Also always ask me about" in the integration's options.

## Alerts with photos and buttons

```yaml
actions:
  - action: bluechatbox.ask
    data:
      message: Someone's at the front door.
      camera: camera.porch
      buttons:
        - Turn on the porch light
        - Ignore
    response_variable: answer
  - if: "{{ answer.action == 'Turn on the porch light' }}"
    then:
      - action: light.turn_on
        target:
          entity_id: light.porch
```

- `bluechatbox.ask` sends a message with buttons and waits for the tap (5 minutes unless you set `timeout`).
- `bluechatbox.send_message` sends and moves on. Buttons on it fire the event `bluechatbox_button`.
- Both take `chat` (a group's name; your own chat if left out), `camera`, or `image` (a picture file Home
  Assistant is allowed to read).
- There's also a standard notify entity for your chat and for each group.
- In a group, only you and people you trust can use the buttons. The answer says who tapped: `person`,
  `user_id` and `is_owner`.

## Groups

Add your home to a BlueChatBox group. It answers when someone mentions it or replies to it.

- **You** control it as in your own chat.
- **People you trust**, such as a partner, can control everyday things without asking you each time. Pick
  them in the integration's options; they show up there after they've written in a group your home is in.
- **Anyone else's** request comes to you as a card first, questions about your home included.

## End-to-end encryption

Turn it on in the app, in Chat Info of your chat with your home. Messages, photos and buttons in that chat
are then encrypted on your devices and on the computer running Home Assistant. It uses MLS (RFC 9420)
through the open-source [`bluechatbox-mls`](https://github.com/bluechatbox/bluechatbox-mls) package.

- Only you can turn it on or off, in the app. If BlueChatBox says it's off without your app's signed
  confirmation, your home sends nothing unencrypted. The action `bluechatbox.accept_encryption_off` accepts it.
- Group chats aren't part of it.
- The server still sees who talks to whom and when, and how big messages are.

## Privacy

- The home's sign-in and encryption keys are in `.storage/bluechatbox` in your Home Assistant
  configuration folder. The same folder keeps up to 5,000 recent decrypted messages as plain text, because
  an encrypted message can be decrypted only once. Home Assistant backups include this folder, so keep
  them safe. Removing the integration deletes it.
- The integration talks only to bluechatbox.com and BlueChatBox's file storage. No telemetry.

## Tests

`sh tests/run.sh` runs them inside Home Assistant's own container.

MIT License.
