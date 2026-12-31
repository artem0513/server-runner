"""Everything the jobs rely on in LinkedIn's pages: addresses, selectors, texts and button labels.

LinkedIn changes its pages without notice. When a job starts failing, compare the page saved by
runner.browser.diagnostics with the values here; they are the only place to adjust.
All values are for the English interface of the logged-in account.
"""

# --- Addresses ------------------------------------------------------------------------------
SEARCH_URL = (
    "https://www.linkedin.com/search/results/people/?keywords={keywords}"
    "&network=%5B%22S%22%2C%22O%22%5D&page={page}"
)
# LinkedIn opens the "add a note" dialog for a profile through this endpoint.
# Going there directly makes an invitation independent of the search page that
# the person was found on, which is what breaks when results are paginated.
PRELOAD_URL = "https://www.linkedin.com/preload/search-custom-invite/?vanityName={vanity}"
COMPOSE_URL = "https://www.linkedin.com/sharing/compose"
ACTIVITY_URL = "https://www.linkedin.com/in/me/recent-activity/all/"
FEED_URL = "https://www.linkedin.com/feed/"
POST_URL = "https://www.linkedin.com/feed/update/urn:li:activity:{activity}/"
PROFILE_URL = "https://www.linkedin.com/in/{slug}"
# Tabs on this domain are LinkedIn tabs for tidy-tabs.
LINKEDIN_DOMAIN = "linkedin.com"
# LinkedIn sends a signed-out or challenged session to these paths instead of the page asked for.
SIGNED_OUT_PATHS = ("/login", "/uas/login", "/checkpoint", "/authwall")

# --- People search and invitations ----------------------------------------------------------
INVITE_LINK = 'a[aria-label^="Invite "], button[aria-label^="Invite "]'
# A result card links to the person's own profile.
PROFILE_LINK = 'a[href*="/in/"]'
# A result card on the search page, whether or not it can still be invited ("Pending", "Follow").
RESULT_PROFILE_LINK = 'main a[href*="/in/"]'
# Query parameter of an invite link (and of PRELOAD_URL) that carries the person's profile slug.
INVITE_SLUG_PARAM = "vanityName"
# Separator between the name and the connection degree on a result card ("Name • 2nd").
CARD_SEPARATOR = "•"
# Connection degree after the name, as a regular expression valid in Python and JavaScript.
# Either a bullet or a middle dot separates the name from the degree today.
DEGREE_MARKS = r"[•·]\s*(?:1st|2nd|3rd\+?)"
DEGREE_PATTERN = CARD_SEPARATOR + r"\s*(1st|2nd|3rd\+?)"
INVITE_DIALOG_TEXT = "Add a note to your invitation"
# Shown by LinkedIn's weekly-limit window, before the dialog or instead of a sent invitation.
INVITE_LIMIT_TEXT = "invitation limit"
ADD_NOTE_LABEL = "Add a note"
SEND_LABEL = "Send"
SEND_WITHOUT_NOTE_LABEL = "Send without a note"
# Resources the invitation run never needs: blocking them saves bandwidth, memory and CPU on a small
# server. DevTools URL patterns; the block lives only in the invitation run's own DevTools session.
INVITE_BLOCKED_URLS = ("*.jpg", "*.jpeg", "*.png", "*.gif", "*.webp", "*.svg", "*.mp4", "*.webm", "*.m3u8",
                       "*.woff", "*.woff2", "*.ttf", "*media.licdn.com/*", "*dms.licdn.com/*")

# --- Post composer --------------------------------------------------------------------------
COMPOSER_DIALOG = 'dialog[data-testid="dialog"]'
COMPOSER_EDITOR = COMPOSER_DIALOG + " .ProseMirror"
MEDIA_LABEL = "Media"
FILE_INPUT = "input[type=file]"
ALT_TEXT_LABEL = "Alternative text"
ALT_TEXT_AREA = 'textarea[placeholder*="describe" i]'
ALT_TEXT_CONFIRM_LABELS = ("Add", "Save")
IMAGE_NEXT_LABEL = "Next"
POST_LABEL = "Post"
POLL_LABELS = ("Create a poll", "Poll", "Add a poll")
MORE_POST_LABELS = ("Expand content types", "More", "More options", "Add more", "More post options", "Show more options")
POLL_ADD_LABELS = ("Add option", "Add an option")
POLL_DONE_LABELS = ("Done",)
POLL_FIELDS = 'textarea, input:not([type]), input[type="text"]'
POST_DONE_TEXTS = ("Post successful", "View post")
# The success toast's link text; only this link is trusted as the new post's address.
POST_VIEW_LABEL = "View post"
# The success toast links to the new post; feed cards carry the post's activity URN.
POST_LINK = 'a[href*="/feed/update/urn:li:activity:"]'
POST_CARD = '[data-urn*="urn:li:activity:"]'

# --- Published posts ------------------------------------------------------------------------
POST_ANALYTICS_LINK = 'a[href*="/analytics/post-summary/urn:li:activity:"]'
# aria-label patterns (JavaScript regular expressions, case-insensitive) of the counters under a post.
REACTIONS_LABELS = ("^Reaction button state", "reactions? button")
COMMENTS_LABELS = ("^Comment$", "^Comments?$")
REPOSTS_LABELS = ("^Repost$",)

# --- Engagement: feed posts, comments, replies (markup probed 2026-11-30) --------------------
# Every feed post is a list item; its menu button names the author.
FEED_ITEM = '[role="listitem"]'
POST_AUTHOR_PREFIX = "Open control menu for post by "
# The like button of a post the account has not reacted to yet.
POST_UNLIKED = 'button[aria-label="Reaction button state: no reaction"]'
COMMENT_LABEL = "Comment"
REPLY_LABEL = "Reply"
# Until clicked, the editor on a post page is a placeholder with this label and no contenteditable.
COMMENT_EDITOR = '[aria-label="Text editor for creating comment"]'
# The send button appears next to the editor once it holds text; it has a text, no aria-label.
COMMENT_SUBMIT_TEXTS = ("Comment", "Reply")
# Each comment (and each reply) carries its comment URN in its id.
COMMENT_NODE = '[id^="replaceableComment_urn:li:comment:"]'
COMMENT_ID_PREFIX = "replaceableComment_"
COMMENT_AUTHOR_PREFIX = "View more options for "
COMMENT_AUTHOR_SUFFIX = "’s comment."
# Feed items with this text are ads.
PROMOTED_TEXT = "Promoted"
# The feed's comment button only opens other people's comments; a post's own page has the editor.
# The post menu's item copies the post's link, which the job reads instead of the clipboard.
MENU_ITEM = '[role="menuitem"]'
POST_COPY_LINK_TEXT = "Copy link to post"

# --- Popular posts to learn from (markup probed 2026-12-03) ---------------------------------
# Post search, this week, by relevance; keywords are URL-encoded.
CONTENT_SEARCH_URL = (
    "https://www.linkedin.com/search/results/content/?keywords={keywords}"
    "&datePosted=%22past-week%22&sortBy=%22relevance%22"
)
# The counters under a feed post are buttons with these aria-labels; their text is the count
# ("1,252", "2K", or a zero-width space when there is none).
REACTION_BUTTON_PREFIX = "Reaction button state"
REPOST_LABEL = "Repost"
# A truncated post text ends with this button; clicking it only expands the text on the page.
SEE_MORE_TEXT = "… more"
# An image in a post (not an avatar) has this alt text; a video post has a <video> element.
POST_IMAGE_ALT = "View image"
MESSAGES_URL = "https://www.linkedin.com/messaging/thread/new/"
CHAT_ITEM = "li.msg-conversation-listitem"
CHAT_NAME = ".msg-conversation-listitem__participant-names"
CHAT_LAST = ".msg-conversation-card__message-snippet"
CHAT_UNREAD = ".msg-conversation-card__message-snippet--unread"
CHAT_OWN_PATTERN = r"^You\b"
CHAT_LINK = ".msg-conversation-listitem__link"
CHAT_TITLE = ".msg-entity-lockup__entity-title"
CHAT_MENU_BUTTON = ".msg-title-bar .msg-thread-actions__control"
CHAT_MENU_ITEM = ".msg-title-bar .msg-thread-actions__dropdown-option"
MARK_UNREAD_TEXT = "Mark as unread"
MESSAGE_NODE = ".msg-s-event-listitem"
MESSAGE_SENT_NODE = MESSAGE_NODE + ":not(.msg-s-event-listitem--other)"
MESSAGE_BODY = ".msg-s-event-listitem__body"
MESSAGE_EXTRAS = (".msg-s-event-listitem__actions-container, .msg-s-message-group__meta, .msg-s-event-listitem__link, "
                  ".msg-s-event-listitem__seen-receipts, [class*='msg-reactions-']")
MESSAGE_EDITOR = ".msg-form__contenteditable"
MESSAGE_SEND_BUTTON = ".msg-form__send-button:not([disabled])"
MESSAGE_FILE_INPUT = '.msg-form input[type="file"][accept*=".pdf"]'
MESSAGE_FILES = ".msg-form__attachment-list"
MESSAGE_FILE_REMOVE = MESSAGE_FILES + " button"
FILE_READY_TEXT = "Attached"
