import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + '/..')

from collections.abc import KeysView
from email.message import EmailMessage
from email.utils import parseaddr
from logging import WARNING, Formatter, StreamHandler, getLogger, shutdown
from smtplib import SMTP_SSL, SMTPException, SMTPResponseException
from socket import create_connection
from time import sleep
from typing import cast

from alibabacloud_alidns20150109 import models as alidns_20150109_models
from alibabacloud_alidns20150109.client import Client as Alidns20150109Client
from alibabacloud_credentials.client import Client as CredentialClient
from alibabacloud_credentials.models import Config as CredentialConfig
from alibabacloud_tea_openapi import models as open_api_models
from darabonba.runtime import RuntimeOptions as util_runtime_options


def create_client() -> Alidns20150109Client:
    access_key_id = os.environ.get('ALIBABA_CLOUD_ACCESS_KEY_ID')
    access_key_secret = os.environ.get('ALIBABA_CLOUD_ACCESS_KEY_SECRET')
    role_arn = os.environ.get('ALIBABA_CLOUD_ROLE_ARN')
    if not (access_key_id and access_key_secret and role_arn):
        raise OSError('未找到阿里云信息！')
    credentials_config = CredentialConfig(
        type='ram_role_arn',
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        role_arn=role_arn,
        role_session_name='scf',
        role_session_expiration=1000,
    )
    credentials_client = CredentialClient(credentials_config)
    config = open_api_models.Config(
        credential=credentials_client, endpoint='alidns.aliyuncs.com'
    )
    return Alidns20150109Client(config)


def list_record(
    client: Alidns20150109Client,
) -> dict[str, tuple[str, str]]:
    logger.info('开始获取 DNS 记录。')
    describe_sub_domain_records_request = (
        alidns_20150109_models.DescribeSubDomainRecordsRequest(
            sub_domain='mc2gslb.xiaozhiyuqwq.top'
        )
    )
    runtime = util_runtime_options()
    resp = client.describe_sub_domain_records_with_options(
        describe_sub_domain_records_request, runtime
    )
    domain_records = resp.body.domain_records.record
    logger.info('成功获取 DNS 记录，共 %s 条。', len(domain_records))
    return {
        item.__dict__['value']: (item.__dict__['record_id'], item.__dict__['status'])
        for item in list(domain_records)
    }


def set_status(client: Alidns20150109Client, record_id: str, status: str) -> None:
    set_domain_record_status_request = (
        alidns_20150109_models.SetDomainRecordStatusRequest(
            status=status, record_id=record_id
        )
    )
    runtime = util_runtime_options()
    resp = client.set_domain_record_status_with_options(
        set_domain_record_status_request, runtime
    )
    logger.info('%s: %s', record_id, cast(str, resp.body.status))


def email_bootstrap() -> dict[str, str]:
    mail_user = os.environ.get('MAIL_USER')
    mail_pass = os.environ.get('MAIL_PASS')
    recv_str = os.environ.get('MAIL_RECV')
    if not (mail_user and mail_pass and recv_str):
        raise OSError('未找到可用邮箱！')
    _, from_addr = parseaddr(mail_user)
    email_info: dict[str, str] = {
        'smtp_host': 'smtp.mx.cloudflare.net',
        'login_name': 'api_token',
        'mail_pass': mail_pass,
        'from_addr': from_addr,
        'from_full': mail_user,
        'recv_str': recv_str,
    }
    return email_info


def email_write(content: dict[str, bool]) -> str:
    if not content:
        return ''
    content_lt: list[str] = []
    for host, real_status in content.items():
        content_lt.append(f'{host}：当前在线' if real_status else f'{host}：当前离线')
    content_str = '\n'.join(content_lt)
    body = (
        # '这是一封测试邮件，下面的数据是模拟数据，并不代表真实情况。\n\n'
        '监测到以下节点的 FRP 转发状态变化，DNS 记录已相应调整。\n\n'
        f'{content_str}\n\n'
        '本邮件由定时拨测脚本自动发送，请勿回复\n'
    )
    return body


def email_send(msg_body: str) -> None:
    email_info = email_bootstrap()
    recv_list: list[str] = email_info['recv_str'].split(', ')
    msg = EmailMessage()
    msg.set_content(msg_body)
    msg['From'] = email_info['from_full']
    msg['To'] = 'undisclosed-recipients:;'
    msg['Subject'] = '服务器连通性提示'
    logger.info('开始发送邮件。')
    try:
        with SMTP_SSL(email_info['smtp_host'], 465, timeout=3) as smtp_object:
            _ = smtp_object.login(email_info['login_name'], email_info['mail_pass'])
            _ = smtp_object.sendmail(
                email_info['from_addr'], recv_list, msg.as_string()
            )
            logger.info('邮件发送成功。')
    except SMTPResponseException as e:
        raise SMTPException('SMTP 响应码错误。') from e
    except SMTPException as e:
        raise SMTPException('其他 SMTP 错误。') from e


def test_dns(
    client: Alidns20150109Client,
    records_dict: dict[str, tuple[str, str]],
    host_status: dict[str, bool],
) -> dict[str, bool]:
    switched: dict[str, bool] = {}
    for host, (record_id, remote_status) in records_dict.items():
        local_status = host_status[host]
        if (local_status and remote_status.upper() == 'ENABLE') or (
            not local_status and remote_status.upper() == 'DISABLE'
        ):
            logger.info('%s 匹配状态 %s。', host, remote_status)
            continue
        if local_status:
            logger.warning('%s 拨测成功，而 DNS 状态为 %s。', host, remote_status)
            switched[host] = local_status
            set_status(client, record_id, 'Enable')
            continue
        logger.warning('%s 拨测失败，而 DNS 状态为 %s。', host, remote_status)
        switched[host] = local_status
        set_status(client, record_id, 'Disable')
    return switched


def test_host(host: str, port: int) -> bool:
    try:
        logger.info('%s - 开始。', host)
        with create_connection((host, port), timeout=3):
            logger.info('%s - 成功。', host)
            return True
    except OSError as e:
        logger.warning('%s - %s', host, repr(e))
        return False


def test_hosts(host_list: KeysView[str], port: int = 33890) -> dict[str, bool]:
    host_status: dict[str, bool] = {}
    for host in host_list:
        if test_host(host, port):
            host_status[host] = True
            continue
        sleep(2)
        host_status[host] = test_host(host, port)
    return host_status


def main_handler(event: dict[str, str | int], context: dict[str, str | int]) -> None:
    _ = (event, context)
    try:
        client = create_client()
        records_dict = list_record(client)
        records_dict = {
            'example.com': ('123456', 'ENABLE'),
        }
        host_status = test_hosts(records_dict.keys())
        if True in host_status.values():
            msg_body = email_write(test_dns(client, records_dict, host_status))
        else:
            host_str = '\n'.join(host_status.keys())
            msg_body = (
                # '这是一封测试邮件，下面的数据是模拟数据，并不代表真实情况。\n\n'
                '监测到所有节点均不可用，请尽快进行排查。未修改 DNS 记录。\n\n'
                '节点列表如下：\n'
                f'{host_str}\n\n'
                '本邮件由定时拨测脚本自动发送，请勿回复\n'
            )
        if msg_body:
            email_send(msg_body)
    except Exception as e:
        logger.exception('未知异常。')
        msg_body = (
            # '这是一封测试邮件，下面的数据是模拟数据，并不代表真实情况。\n\n'
            '云函数运行中出现未知异常，请尽快进行排查。\n\n'
            f'异常信息概要：{e!r}\n\n'
            '本邮件由定时拨测脚本自动发送，请勿回复\n'
        )
        email_send(msg_body)
    finally:
        shutdown()


logger = getLogger(__name__)
logger.handlers.clear()
logger.setLevel(WARNING)
formatter = Formatter('[%(levelname)s] - %(asctime)s - %(message)s')
stream_handler = StreamHandler()
stream_handler.setFormatter(formatter)
logger.addHandler(stream_handler)

if __name__ == '__main__':
    main_handler({}, {})
