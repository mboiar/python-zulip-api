from typing import Any, Dict, Optional, List, Set
import random
import secrets
import logging
import json
import os
from datetime import datetime
import re
from datetime import datetime, timedelta, timezone

import zulip
from zulip_bots.lib import AbstractBotHandler
import gitlab

from utils import REVIEW_REPLIES, MR_NOT_FOUND_REPLIES, NOBODY_ELIGIBLE_REPLIES


__version__ = "2.0.0"

logger = logging.getLogger(__name__)
gl = gitlab.Gitlab.from_config("satlab", ["python-gitlab.cfg"])
gl.auth()
BOT_GITLAB_ID = gl.user.id
ASSIGNMENT_NOTE_IDS_KEY = "assign_reviewer_note_ids"
cfg_path = os.environ.get(
            "REVIEWERS_FILE",
            os.path.join(os.path.dirname(__file__), "reviewers.json"),
        )


class ReviewAssignerHandler:
    # Cached bot identity to avoid API calls on every message
    _bot_full_name: Optional[str] = None
    _bot_user_id: Optional[int] = None
    
    group = None
    reviewer_names = None
    special_reviewers = None

    def _load_config(self, stream_name):
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            logger.error("Members config file not found: %s", cfg_path)
            return None
        except Exception:
            logger.exception("Failed to load members config: %s", cfg_path)
            return None

        # If config is a single list, use it for all streams
        if isinstance(data, list):
            try:
                return [int(x) for x in data]
            except Exception:
                logger.exception("Invalid member IDs in members config list")
                return None

        # Expect mapping of stream -> list
        if not isinstance(data, dict):
            logger.error("Members config must be a dict or list: %s", type(data))
            return None

        reviewer_data = data.get(stream_name)

        if reviewer_data is not None:
            self.reviewer_names = reviewer_data.get("members")
            self.special_reviewers = reviewer_data.get("tags")
            self.group = gl.groups.get(reviewer_data.get("gitlab_group_id"), lazy=True)


    def _get_review_counts(self, bot_handler) -> Dict[int, int]:
        now = datetime.now(timezone.utc)
        month_end = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_start = (month_end - timedelta(days=1)).replace(day=1)

        members_response = bot_handler._client.get_members()
        if members_response["result"] != "success":
            raise RuntimeError(
                f"Failed to get Zulip members: {members_response.get('msg')}"
            )

        users_by_name: Dict[str, List[int]] = {}
        for member in members_response["members"]:
            key = member["full_name"].casefold()
            users_by_name.setdefault(key, []).append(member["user_id"])

        counts: Dict[int, int] = {}
        merge_requests = self.group.mergerequests.list(
            state="all", scope="all", get_all=True
        )

        for summary in merge_requests:
            project = gl.projects.get(summary.project_id, lazy=True)
            mr = project.mergerequests.get(summary.iid, lazy=True)
            approval_state = mr.approvals.get()

            for approval in approval_state.approved_by:
                approved_at_value = approval.get("approved_at")
                if not approved_at_value:
                    logger.warning("Approval on MR %s has no approved_at timestamp", mr.iid)
                    continue

                approved_at = datetime.fromisoformat(
                    approved_at_value.replace("Z", "+00:00")
                )
                if not month_start <= approved_at < month_end:
                    continue

                name = approval["user"]["name"].casefold()
                matching_ids = users_by_name.get(name, [])
                if len(matching_ids) != 1:
                    logger.warning(
                        "Could not uniquely map GitLab approver %r to a Zulip user",
                        approval["user"]["name"],
                    )
                    continue

                zulip_user_id = matching_ids[0]
                counts[zulip_user_id] = counts.get(zulip_user_id, 0) + 1

        return counts

    def _gitlab_get_mr_list(self, return_open: bool, result_count: int=None):
        if result_count is None:
            return self.group.mergerequests.list(state=('opened' if return_open else "closed"), scope='all', draft=False, get_all=True)
        else:
            return self.group.mergerequests.list(state=('opened' if return_open else "closed"), scope='all', draft=False, get_all=False, per_page=result_count)
    
    def usage(self) -> str:
         return """
            ReviewBot v2.0.
            I help with merge request reviews. Automatically synced with Gitlab.

            • **@ReviewBot assign <link|id>** - picks two random reviewers for **link**
            • **@ReviewBot assign <link|id> @**<username1>** ...** - assigns reviewers for **link**
            • **@ReviewBot leaderboard** - shows top reviewers from the last month
            • **@ReviewBot list** - lists active merge requests
            • **@ReviewBot list n** - lists **n** most recent active merge requests
                                            """

    def _init_identity(self, bot_handler: AbstractBotHandler) -> None:
        """Fetch and cache the bot's own full name and user ID."""
        if self._bot_full_name is not None:
            return
        try:
            client = bot_handler._client
            profile = client.get_profile()
            if profile["result"] == "success":
                self._bot_full_name = profile["full_name"]
                self._bot_user_id = profile["user_id"]
                logger.info("Bot identity: %s (ID %d)", self._bot_full_name, self._bot_user_id)
            else:
                logger.error("Failed to fetch bot profile: %s", profile.get("msg"))
        except Exception:
            logger.exception("Cannot initialize bot identity")

    def _get_reviewers(
        self, client: zulip.Client, stream_name: str, reviewer_names: List[str] = None
    ) -> Optional[List[Dict]]:
        """Load list of user IDs for `stream_name` from a dict or an external JSON file.

        The JSON file should be a mapping of stream names to lists of user IDs, e.g.
        {
            "": ["John Doe", "Jan Paweł"],
        }

        The default file is `reviewers.json` next to this module. You
        can override it by setting the environment variable `REVIEWERS_FILE`.
        """

        if reviewer_names is None or len(reviewer_names) == 0:
            self._load_config(stream_name)
            reviewer_names = self.reviewer_names

        if reviewer_names is None or len(reviewer_names) == 0:
            logger.error("No member list for stream '%s' in %s", stream_name, cfg_path)
            return None
        
        all_members = []

        try:
            result = client.get_members()
            if result["result"] != "success":
                logger.error("Failed to get subscribers: %s", result.get("msg"))
                return None
            all_members = result["members"]
        except Exception:
            logger.exception("Exception fetching stream subscribers")
            return None

        logger.debug(reviewer_names)

        special_reviewers = {tag:[usr["user_id"] for usr in all_members if usr["full_name"] in r] for tag,r in self.special_reviewers.items()}
        return [usr for usr in all_members if usr["full_name"] in reviewer_names], special_reviewers

    def _pick_two(self, members: List[Dict], exclude: Set[int], include: Set[int]) -> List[int]:
        candidates = [p for p in members if (p["user_id"] not in exclude)]

        if not include:
            if len(candidates) < 2:
                return candidates
            return random.sample(candidates, 2)

        required = [member for member in candidates if member["user_id"] in include]
        if not required:
            return []

        first = random.choice(required)
        remaining = [
            member for member in candidates if member["user_id"] != first["user_id"]
        ]
        return [first, *random.sample(remaining, min(1, len(remaining)))]

    def handle_message(
        self, message: Dict[str, Any], bot_handler: AbstractBotHandler
    ) -> None:
        # Only react to stream messages
        if message.get("type") != "stream":
            return

        content = message.get("content", "").strip()
        logger.debug(f"{message}")

        if content == "":
            bot_handler.send_reply(message, self.usage())
            return

        content_data = content.split(maxsplit=1)
        cmd = content_data[0].lower()
        client = bot_handler._client

        # Make sure we know who we are
        self._init_identity(bot_handler)
        if not self._bot_full_name:
            bot_handler.send_reply(message, "I cannot identify myself - please check the logs.")
            return
        
        stream_name = message.get("display_recipient")
        self._load_config(stream_name)

        # ---------- LEADERBOARD ----------
        if cmd == "leaderboard":
            self._show_leaderboard(message, bot_handler, stream_name)
            return
       
        if cmd == "assign":

            if len(content_data) < 2:
                bot_handler.send_reply(message, "Please provide a merge request link. Example:\n"
                                            "`@ReviewAssigner assign <link>`")
                return

            payload = content_data[1].split(" ", maxsplit=1)
            mr_title = payload[0]
            try:
                mr_id = int(mr_title.split("/")[-1])
            except Exception as e:
                bot_handler.send_reply(message, secrets.choice(MR_NOT_FOUND_REPLIES))
                return

            mr_list_all = self._gitlab_get_mr_list(True)

            mr_ids_all =  [mr.iid for mr in mr_list_all]
            if mr_id not in mr_ids_all:
                bot_handler.send_reply(message, secrets.choice(MR_NOT_FOUND_REPLIES))
                return

            requested_reviewers = []
            if len(payload) > 1:
                requested_reviewers = re.findall(r"@\*\*(.+?)\*\*", payload[1])

            # Get stream and topic where we were called
            stream_name = message.get("display_recipient")
            if not stream_name:
                bot_handler.send_reply(message, "I can only work in streams.")
                return

            # Fetch subscribers of this stream
            members, special_members = self._get_reviewers(client, stream_name, requested_reviewers)
            if not members:
                bot_handler.send_reply(
                    message,
                    secrets.choice(NOBODY_ELIGIBLE_REPLIES)
                )
                return

            # Decide who to exclude (always exclude the bot itself, maybe the sender)
            exclude = {self._bot_user_id} if self._bot_user_id is not None else set()
            # if message.get("sender_id") and message["sender_id"] != self._bot_user_id:
            #     exclude.add(message["sender_id"])
            mr_summary = next(x for x in mr_list_all if x.iid == mr_id)
            project = gl.projects.get(mr_summary.project_id, lazy=True)
            mr = project.mergerequests.get(mr_summary.iid, lazy=True)

            include = set()
            for tag, r in special_members.items():
                if tag in mr.labels:
                    include.update(r)
        
            zulip_author = next((x for x in members if x["full_name"] == mr.author["name"]), None)
            if zulip_author is not None:
                exclude.add(zulip_author["user_id"])
                
            chosen = self._pick_two(members, exclude, include)
            if not chosen:
                bot_handler.send_reply(message, secrets.choice(NOBODY_ELIGIBLE_REPLIES))
                return

            mentions = " ".join(f"@**{m["full_name"]}**" for m in chosen)
            names = [m["full_name"] for m in chosen]
            ps = secrets.choice(REVIEW_REPLIES)
            reply = f"Reviewers for [{mr.title}]({mr.web_url}): {mentions}\n*{ps}*"

            self.update_mr_reviewers(mr, names, bot_handler)

            resp = bot_handler.send_reply(message, reply)
            return
        
        if cmd == "list":
            result_count = None
            if len(content_data) > 1 and content_data[1].isdigit():
                result_count = content_data[1]
                logger.debug(result_count)
            logger.debug(result_count)
            self.send_active_merge_requests(message, bot_handler, result_count)
            return

        bot_handler.send_reply(message, self.usage())
        return

    def _show_leaderboard(self, message, bot_handler, stream_name):
        counts = self._get_review_counts(bot_handler)
        if not counts:
            bot_handler.send_reply(message, "No reviews completed yet! 😢")
            return

        sorted_reviewers = sorted(counts.items(), key=lambda x: x[1], reverse=True)

        client = bot_handler._client
        leaderboard_lines = ["**🏆 Review Leaderboard**", ""]
        medals = ["🥇", "🥈", "🥉"]
        for rank, (user_id, count) in enumerate(sorted_reviewers[:10], start=1):
            try:
                user = client.get_user_by_id(user_id)
                name = user["user"]["full_name"] if user["result"] == "success" else f"User {user_id}"
            except Exception:
                name = f"User {user_id}"
            prefix = medals[rank-1] if rank <= 3 else f"{rank}."
            leaderboard_lines.append(f"{prefix} **{name}** - {count} review{'s' if count != 1 else ''}")
        bot_handler.send_reply(message, "\n".join(leaderboard_lines))

    def _get_assignment_note_ids(self, bot_handler) -> Dict[str, Optional[int]]:
        try:
            note_ids = bot_handler.storage.get(ASSIGNMENT_NOTE_IDS_KEY)
        except KeyError:
            return {}
        if not isinstance(note_ids, dict):
            raise TypeError("Assignment note ID cache must be a dictionary")
        return note_ids

    def _find_assignment_note(
        self, mr, note_ids: Dict[str, Optional[int]]
    ) -> Optional[Any]:
        cache_key = f"{mr.project_id}:{mr.iid}"
        note_body_prefix = "ReviewBot: assigned "

        if cache_key in note_ids:
            note_id = note_ids[cache_key]
            if note_id is None:
                return None
            try:
                note = mr.notes.get(note_id)
            except gitlab.exceptions.GitlabGetError as error:
                if error.response_code != 404:
                    raise
            else:
                if (
                    note.author["id"] == BOT_GITLAB_ID
                    and note.body.startswith(note_body_prefix)
                ):
                    return note
            note_ids.pop(cache_key, None)

        assign_note = None
        for note in mr.notes.list(get_all=True, activity_filter="only_comments"):
            if (
                note.author["id"] == BOT_GITLAB_ID
                and note.body.startswith(note_body_prefix)
            ):
                assign_note = note

        note_ids[cache_key] = assign_note.id if assign_note is not None else None
        return assign_note

    def send_active_merge_requests(self, message, bot_handler, result_count: int = 5) -> None:
        """Send a human-readable list of active merge requests as a reply to `message`."""

        some_open_mrs = self._gitlab_get_mr_list(True, result_count)
        
        if not some_open_mrs:
            bot_handler.send_reply(message, "No active merge requests.")
            return

        lines = ["**Active Merge Requests**", ""]
        note_ids = self._get_assignment_note_ids(bot_handler)
        original_note_ids = note_ids.copy()
        for e in some_open_mrs:
            project = gl.projects.get(e.project_id, lazy=True)
            mr = project.mergerequests.get(e.iid, lazy=True)
            assign_note = self._find_assignment_note(mr, note_ids)

            if assign_note is None:
                assigned = e.reviewers
                names = []
                for user in assigned:
                        names.append(user["name"])
            else:
                names = assign_note.body[len("ReviewBot: assigned "):].split(",")

            name_str = ", ".join(names) if names else "(no reviewers)"
            lines.append(f"- [{e.title}]({e.web_url}): {name_str}")

        if note_ids != original_note_ids:
            bot_handler.storage.put(ASSIGNMENT_NOTE_IDS_KEY, note_ids)

        bot_handler.send_reply(message, "\n".join(lines))

    def update_mr_reviewers(self, mr, reviewers: List[str], bot_handler):
        pr = gl.projects.get(mr.project_id, lazy=True)
        editable_mr = pr.mergerequests.get(mr.iid, lazy=True)

        note_body_prefix = 'ReviewBot: assigned '
        note_body = note_body_prefix + ",".join(reviewers)
        note_ids = self._get_assignment_note_ids(bot_handler)
        original_note_ids = note_ids.copy()
        assign_note = self._find_assignment_note(mr, note_ids)

        if assign_note is None:
            assign_note = mr.notes.create({'body': note_body})
            note_ids[f"{mr.project_id}:{mr.iid}"] = assign_note.id
        else:
            assign_note.body = note_body
            assign_note.save()

        reviewer_ids = []
        # TODO: cache ids
        for name in reviewers:
            reviewer_ids.append(gl.users.list(search=name, get_all=True)[0].id)
        editable_mr.reviewer_ids = reviewer_ids
        logger.debug(reviewer_ids,reviewers)
        result = editable_mr.save()
        if note_ids != original_note_ids:
            bot_handler.storage.put(ASSIGNMENT_NOTE_IDS_KEY, note_ids)


handler_class = ReviewAssignerHandler