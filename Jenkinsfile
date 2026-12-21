pipeline {
  agent any

  options {
    buildDiscarder(logRotator(numToKeepStr: '60'))
    disableConcurrentBuilds()
    timeout(time: 20, unit: 'MINUTES')
  }

  triggers {
    cron('''TZ=UTC
H 4 * * *''')
  }

  parameters {
    booleanParam(name: 'DRY_RUN', defaultValue: false, description: 'Recolecta e imprime, sin enviar a Datadog')
    booleanParam(name: 'DASHBOARD', defaultValue: true, description: 'Actualiza también el dashboard y los monitores de Datadog')
    string(name: 'DD_NOTIFY', defaultValue: '', description: 'A quién avisan los monitores, por ejemplo @slack-canal o @mail')
  }

  environment {
    SONAR_HOST_URL = 'https://sonar1.etendo.cloud'
    DD_SITE        = 'datadoghq.eu'
    REPORT         = 'report.json'
  }

  stages {
    stage('Test') {
      steps {
        sh 'python3 -m unittest -v test_collect'
      }
    }

    stage('Collect and publish') {
      steps {
        withCredentials([
          string(credentialsId: 'sonar1-token', variable: 'SONAR_TOKEN'),
          string(credentialsId: 'github-read-package-token', variable: 'GITHUB_TOKEN'),
          string(credentialsId: 'datadog-api-key', variable: 'DD_API_KEY'),
          string(credentialsId: 'datadog-app-key', variable: 'DD_APP_KEY')
        ]) {
          script {
            def flags = []
            if (params.DRY_RUN) {
              flags << '--dry-run'
            } else if (params.DASHBOARD) {
              flags << '--dashboard' << '--monitors'
            }
            withEnv(["DD_NOTIFY=${params.DD_NOTIFY}"]) {
              sh "python3 collect.py --out '${env.REPORT}' ${flags.join(' ')}"
            }
          }
        }
      }
    }
  }

  post {
    always {
      archiveArtifacts(artifacts: env.REPORT, allowEmptyArchive: true)
    }
  }
}
