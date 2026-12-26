"""保留上游音源注册名，首次构建客户端或显式导入类时才加载对应模块。"""
from functools import partial
from importlib import import_module

from ..utils import BaseModuleBuilder
from .base import BaseMusicClient, BaseMusicClientKwargs

_CLIENT_MODULES = {
    "QQMusicClient": ".qq",
    "KugouMusicClient": ".kugou",
    "StreetVoiceMusicClient": ".streetvoice",
    "SodaMusicClient": ".soda",
    "FiveSingMusicClient": ".fivesing",
    "NeteaseMusicClient": ".netease",
    "QianqianMusicClient": ".qianqian",
    "MiguMusicClient": ".migu",
    "KuwoMusicClient": ".kuwo",
    "BilibiliMusicClient": ".bilibili",
    "BodianMusicClient": ".bodian",
    "MOOVMusicClient": ".moov",
    "YouTubeMusicClient": ".youtube",
    "JooxMusicClient": ".joox",
    "AppleMusicClient": ".apple",
    "JamendoMusicClient": ".jamendo",
    "SoundCloudMusicClient": ".soundcloud",
    "DeezerMusicClient": ".deezer",
    "QobuzMusicClient": ".qobuz",
    "SpotifyMusicClient": ".spotify",
    "TIDALMusicClient": ".tidal",
    "FMAMusicClient": ".fma",
    "JioSaavnMusicClient": ".jiosaavn",
    "OpenGameArtMusicClient": ".opengameart",
    "SunoMusicClient": ".suno",
    "WikimediaCommonsMusicClient": ".wikimediacommons",
    "AudiusMusicClient": ".audius",
    "CCMixterMusicClient": ".ccmixter",
    "XimalayaMusicClient": "..audiobooks",
    "LizhiMusicClient": "..audiobooks",
    "QingtingMusicClient": "..audiobooks",
    "LRTSMusicClient": "..audiobooks",
    "ITunesMusicClient": "..audiobooks",
    "MP3JuiceMusicClient": "..common",
    "TuneHubMusicClient": "..common",
    "GDStudioMusicClient": "..common",
    "MyFreeMP3MusicClient": "..common",
    "JBSouMusicClient": "..common",
    "XiaoBaiMusicClient": "..common",
    "MituMusicClient": "..thirdpartysites",
    "BuguyyMusicClient": "..thirdpartysites",
    "GequbaoMusicClient": "..thirdpartysites",
    "YinyuedaoMusicClient": "..thirdpartysites",
    "XiagebaMusicClient": "..thirdpartysites",
    "FangpiMusicClient": "..thirdpartysites",
    "FiveSongMusicClient": "..thirdpartysites",
    "KKWSMusicClient": "..thirdpartysites",
    "GequhaiMusicClient": "..thirdpartysites",
    "HeishanMusicClient": "..thirdpartysites",
    "HTQYYMusicClient": "..thirdpartysites",
    "TwoT58MusicClient": "..thirdpartysites",
    "YinyuekuMusicClient": "..thirdpartysites",
    "GequkeMusicClient": "..thirdpartysites",
    "MGMP3MusicClient": "..thirdpartysites",
    "LeedodoMusicClient": "..thirdpartysites",
    "SgogoMusicClient": "..thirdpartysites",
    "XMFWAVMusicClient": "..thirdpartysites",
}


def __getattr__(name):
    if name not in _CLIENT_MODULES:
        raise AttributeError(name)
    client = getattr(import_module(_CLIENT_MODULES[name], __name__), name)
    globals()[name] = client
    return client


def _create(name, **kwargs):
    client = globals().get(name) or __getattr__(name)
    return client(**kwargs)


class MusicClientBuilder(BaseModuleBuilder):
    REGISTERED_MODULES = {name: partial(_create, name) for name in _CLIENT_MODULES}


BuildMusicClient = MusicClientBuilder().build
