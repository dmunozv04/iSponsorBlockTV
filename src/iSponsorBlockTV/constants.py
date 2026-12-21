userAgent = "iSponsorBlockTV/0.1"
SponsorBlock_service = "youtube"
SponsorBlock_actiontype = "skip"

SponsorBlock_api = "https://sponsor.ajay.app/api/"
Youtube_api = "https://www.googleapis.com/youtube/v3/"
Youtube_next_api = "https://www.youtube.com/youtubei/v1/next"
Youtube_next_client_version = "7.20250101.00.00"
Youtube_next_user_agent = "Mozilla/5.0"

skip_categories = (
    ("Sponsor", "sponsor"),
    ("Self Promotion", "selfpromo"),
    ("Intro", "intro"),
    ("Outro", "outro"),
    ("Music Offtopic", "music_offtopic"),
    ("Interaction", "interaction"),
    ("Exclusive Access", "exclusive_access"),
    ("Preview/Recap", "preview"),
    ("Filler", "filler"),
    ("Hook/Greetings", "hook"),
)

youtube_client_blacklist = ["TVHTML5_FOR_KIDS"]


config_file_blacklist_keys = ["config_file", "data_dir"]

github_wiki_base_url = "https://github.com/dmunozv04/iSponsorBlockTV/wiki"
