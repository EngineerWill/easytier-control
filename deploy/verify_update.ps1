#requires -Version 5.1
# Installed verifier. Arguments are private local paths, never strings from the mirror.
param([Parameter(Mandatory)][string]$SiteCa, [Parameter(Mandatory)][string]$Folder)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

function Read-SiteCertificate([string]$Path) {
    $pem = [IO.File]::ReadAllText($Path)
    if ($pem -cnotmatch '\A\s*-----BEGIN CERTIFICATE-----\s*([A-Za-z0-9+/=\s]+)-----END CERTIFICATE-----\s*\z') {
        throw 'Invalid certificate'
    }
    return [Security.Cryptography.X509Certificates.X509Certificate2]::new(
        [Convert]::FromBase64String($Matches[1]))
}

$root = Read-SiteCertificate $SiteCa
$leaf = Read-SiteCertificate ([IO.Path]::Combine($Folder,'publisher.crt'))
$chain = [Security.Cryptography.X509Certificates.X509Chain]::new()
$rsa = $null
try {
    if ($leaf.Subject -cne 'CN=et-control-updates') { throw 'Wrong signer' }
    $eku = $leaf.Extensions['2.5.29.37']
    if (!$eku -or $eku.EnhancedKeyUsages.Count -ne 1 -or
        $eku.EnhancedKeyUsages[0].Value -ne '1.3.6.1.5.5.7.3.3') { throw 'Wrong certificate purpose' }
    $policy = $chain.ChainPolicy
    $policy.RevocationMode = 'NoCheck'
    $policy.VerificationFlags = 'AllowUnknownCertificateAuthority'
    $null = $policy.ExtraStore.Add($root)
    $null = $policy.ApplicationPolicy.Add([Security.Cryptography.Oid]::new('1.3.6.1.5.5.7.3.3'))
    if ($policy.PSObject.Properties['DisableCertificateDownloads']) {
        $policy.DisableCertificateDownloads = $true
    }
    if (!$chain.Build($leaf) -or $chain.ChainElements.Count -ne 2 -or
        [Convert]::ToBase64String($chain.ChainElements[1].Certificate.RawData) -cne
        [Convert]::ToBase64String($root.RawData)) { throw 'Wrong site root' }
    $rsa = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($leaf)
    $message = [IO.File]::ReadAllBytes([IO.Path]::Combine($Folder,'approval.json'))
    $sig = [IO.File]::ReadAllBytes([IO.Path]::Combine($Folder,'approval.sig'))
    if (!$rsa.VerifyData($message, $sig, [Security.Cryptography.HashAlgorithmName]::SHA256,
        [Security.Cryptography.RSASignaturePadding]::Pkcs1)) { throw 'Bad signature' }
} finally {
    if ($rsa) { $rsa.Dispose() }
    $chain.Dispose()
    $leaf.Dispose()
    $root.Dispose()
}
